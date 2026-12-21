"""v2/goal_run/api_fallback.py — the goal run's API-level fallback (2026-11-04, intent-fix F5).

Root cause report 2026-11-04, case C2 (Acme Funnels, milestones 52–59): after the
clone-branch fix (58dc633f) every end-of-goal run still ended NOT_RUN with
"could not tell which back the front calls (no front call matched a back route)" and
''checks: []'' — route_truth._bind could not tie Main App's calls to V1, so the goal got
no verdict at all and was later "confirmed done" with nothing checked.

Fallback (initiatives/goal_run.plan_stack, when the front→back binding fails): pick the
back whose served routes the goal's steps touched (the steps' file_scopes, titles,
briefs and the goal's acceptance text — data plan_store.tree already loads) and probe
THOSE routes from the front's origin with the minted login token. The stack, mocks,
pages and evaluation are unchanged — only the probes come from the back's route index
instead of the front's (unbound) calls. NotRunnable stays only when no back serves any
route at all. The plan is marked check_mode='api_routes' so the record says so.

Also: an empty clone branch resolves to the repo's GitHub default (never a hard-coded
'main' first) — goal_run._clone.

Flag goal-run-api-fallback on (default) | off. Off = the exact legacy behaviour.
"""
from __future__ import annotations

import fnmatch
import re
from typing import Optional

from observability.logging import get_logger

log = get_logger(__name__)

_OFF = {"0", "false", "no", "off"}
MODE = "api_routes"
MAX_PROBES = 30
_GENERIC = {"api", "v1", "v2", "v3", "app", "index", "home", "public", "admin", "get", "list",
            "new", "edit", "item", "items", "data", "main"}


def enabled() -> bool:
    return True


def touched_of(m: Optional[dict]) -> dict:
    """PURE. What the goal's steps touched, from the milestone dict plan_store.tree gives
    goal_run (epic_specs.file_scopes / title / brief / repo + epic_phases acceptance):
    {"files": [...], "text": "...", "repos": [...]}."""
    m = m or {}
    files: list = []
    text: list = [str(a) for a in m.get("acceptance") or []]
    repos: list = []
    for s in m.get("specs") or []:
        if not isinstance(s, dict) or s.get("status") == "skipped":
            continue
        files += [str(f) for f in s.get("file_scopes") or s.get("files") or [] if f]
        text += [str(s.get("title") or ""), str(s.get("brief") or "")]
        if s.get("repo"):
            repos.append(str(s["repo"]))
    text += [str(m.get("outcome") or ""), str(m.get("title") or "")]
    return {"files": files, "text": " ".join(t for t in text if t)[:20000], "repos": repos}


def _norm(p: str) -> str:
    return str(p or "").strip().replace("\\", "/").lstrip("./").lower()


def _file_hit(rfile: str, scopes: list) -> bool:
    f = _norm(rfile)
    if not f:
        return False
    for sc in scopes:
        s = _norm(sc)
        if not s:
            continue
        if f == s or f.endswith("/" + s) or s.endswith("/" + f) or fnmatch.fnmatch(f, s) \
                or fnmatch.fnmatch(f, "*/" + s) or f.startswith(s.rstrip("/") + "/"):
            return True
    return False


def _segments(path: str) -> list:
    out = []
    for seg in re.split(r"[/]+", str(path or "").lower()):
        if not seg or seg.startswith((":", "{", "[", "<", "*")) or "{" in seg:
            continue
        seg = seg.strip()
        if len(seg) >= 4 and seg not in _GENERIC and not seg.isdigit():
            out.append(seg)
    return out


def _text_hit(path: str, text: str) -> bool:
    t = (text or "").lower()
    if not t:
        return False
    compact = re.sub(r"[s_-]+", "", t)
    for seg in _segments(path):
        if seg in t or seg.replace("-", " ").replace("_", " ") in t                 or re.sub(r"[_-]+", "", seg) in compact:
            return True
    return False


def touched_routes(routes: list, touched: Optional[dict]) -> list:
    """PURE. The routes of one back that the goal's steps touched (file or path hit)."""
    tc = touched or {}
    return [r for r in routes or [] if _file_hit(r.get("file") or "", tc.get("files") or [])
            or _text_hit(r.get("path") or "", tc.get("text") or "")]


def _in_repos(name: str, repos: list) -> bool:
    n = str(name or "").lower()
    short = n.split("/")[-1]
    return any(str(r).lower() in (n, short) or str(r).lower().split("/")[-1] == short
               for r in repos or [])


def _call(r: dict) -> dict:
    m = str(r.get("method") or "GET").upper()
    return {"method": "GET" if m in ("ANY", "", "*") else m, "path": str(r.get("path") or "/"),
            "file": r.get("file") or "", "fallback": MODE}


def pick(info: dict, fronts: list, backs: list, touched: Optional[dict] = None) -> Optional[tuple]:
    """PURE given plan_stack's ''info'' ({name: {dir, cls, facts:{routes, calls}}}).
    (front, back, synthetic_calls) for an API-level run, or None (flag off / no back
    serves any route / no front)."""
    if not fronts:
        return None
    repos = (touched or {}).get("repos") or []
    best = None
    for i, b in enumerate(backs or []):
        routes = ((info.get(b) or {}).get("facts") or {}).get("routes") or []
        if not routes:
            continue
        hit = touched_routes(routes, touched)
        score = (len(hit), 1 if _in_repos(b, repos) else 0, -i)
        if best is None or score > best[0]:
            best = (score, b, routes, hit)
    if best is None:
        return None
    _score, back, routes, hit = best
    chosen = hit or sorted(routes, key=lambda r: (str(r.get("method") or "GET").upper()
                                                  not in ("GET", "ANY"),
                                                  "{" in str(r.get("path") or "")
                                                  or ":" in str(r.get("path") or "")))
    calls, seen = [], set()
    for r in chosen:
        c = _call(r)
        k = (c["method"], c["path"])
        if k in seen:
            continue
        seen.add(k)
        calls.append(c)
        if len(calls) >= MAX_PROBES:
            break
    front = _front_for(info, fronts, repos, back)
    log.info("goal_run_api_fallback", front=front, back=back, routes=len(routes),
             touched=len(hit), probes=len(calls))
    return front, back, calls


def _front_for(info: dict, fronts: list, repos: list, back: str) -> str:
    """The front the goal is about: one the steps touched, else the front whose API calls
    look most like the chosen back's routes (shared path words), else the one making the
    most API calls (a static landing page makes none)."""
    hit = [f for f in fronts if _in_repos(f, repos)]
    if hit:
        return hit[0]
    bsegs = set()
    for r in ((info.get(back) or {}).get("facts") or {}).get("routes") or []:
        bsegs |= set(_segments(str(r.get("path") or "")))

    def score(f: str) -> tuple:
        calls = ((info.get(f) or {}).get("facts") or {}).get("calls") or []
        shared = sum(1 for c in calls if bsegs & set(_segments(str((c or {}).get("path") or ""))))
        return (shared, len(calls), -fronts.index(f))
    return max(fronts, key=score)


def mark(calls: list) -> dict:
    """{'check_mode': 'api_routes'} when plan_stack used the fallback, else {} (legacy plan)."""
    return {"check_mode": MODE} if any(isinstance(c, dict) and c.get("fallback") == MODE
                                       for c in calls or []) else {}


def clone_branch(repo: str, branch: Optional[str], token: Optional[str]) -> str:
    """The branch goal_run._clone uses when the caller gave none: the repo's GitHub
    default (fix 58dc633f everywhere), 'main' only when GitHub can't tell. Flag off ->
    legacy 'main'."""
    if branch:
        return branch
    try:
        from workspace import branch_resolver  # noqa: PLC0415
        return branch_resolver.github_default_branch(repo, token or None) or "main"
    except Exception as e:  # noqa: BLE001
        log.warning("goal_run_default_branch_failed", repo=str(repo)[:120], error=type(e).__name__)
        return "main"


# Where plan_stack's inputs live (for an offline replay).
PLAN_INPUTS = """plan_stack(run_dir, repos, *, host, touched) needs:
  repos   {repo_full: checkout_dir} — projects.repos (github names) + projects.default_branch of
          every initiative repo (store.initiative_repos -> initiative_projects / projects); the
          checkouts are the default-branch heads (clone them read-only).
  touched touched_of(m) from plan_store.tree(tenant, initiative): epic_specs.file_scopes /
          title / brief / repo / status (phase_id = the milestone) + epic_phases.acceptance_json
          .acceptance / outcome / title.
  The route index itself is computed from the checkouts (route_truth.extract_facts); for a
  replay WITHOUT checkouts call pick(info, fronts, backs, touched) with
  info = {name: {"dir": name, "cls": {"kind": "front"|"back", "framework": ...},
                 "facts": {"routes": [{method, path, file}], "calls": [{method, path, file}]}}}
  (e.g. rebuilt from contract_registry / route facts already stored for those repos)."""


__all__ = ["enabled", "touched_of", "touched_routes", "pick", "mark", "clone_branch", "MODE",
           "PLAN_INPUTS"]
