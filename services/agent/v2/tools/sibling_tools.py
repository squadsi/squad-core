"""v2/tools/sibling_tools.py — every step can READ the other repos of its project.

2026-11-01 (Alex, ini_677e5dfb8a es94): a Main App step parked three times on
«I can't see V1 code from here» — its file tools reached only its own repo, while
the answer was in Backend V1 (same workspace, default branch newversion).

Read-only by construction: the only operations are list / search / read, on a
private mirror clone per sibling project (initiatives/cross_repo.mirror, dir
'xrepo_<project>', each repo pinned at its real default branch) — never the
working tree a running step of that project uses, never a write.

  extend(tools, tenant_id, project_id, project)   appends the tools to a
        run_unified_analysis toolset (analysis, planning and execution passes);
        a no-op for a mirror itself, without a workspace, or sibling-repo-read off.

2026-11-12 (verifyfix, S-BXS7JH.M2): the tools saw only the first 3 projects
ALPHABETICALLY (SQ_XREPO_MAX_REPOS=3 ranked on an empty question) of a 13-project
workspace, so «Student Portal» answered «unknown project» four times and the step
told the customer the repo wasn't connected. xrepo-all-siblings (default on,
rollback =off in the flag store): every project of the workspace is listed and
readable — resolved by name / id / repo alias; the ranking only orders the list;
a project's branch is resolved when it is first read.
"""
from __future__ import annotations

import json
import re

from observability.logging import get_logger

log = get_logger(__name__)

_MAX_HITS = 40
_MAX_CHARS = 60_000


def enabled() -> bool:
    return True


def all_siblings_on() -> bool:
    try:
        return True
    except Exception as e:  # noqa: BLE001
        log.debug("sibling_tools_flag_failed", error=type(e).__name__)
        return True


def _key(s: str) -> str:
    """Case/space/punctuation-insensitive form: «Student Portal» → «studentportal»."""
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def _names(s: dict) -> list:
    """Every name a sibling answers to: id, project name, repo alias, repo name (slug tail)."""
    out = [str(s.get("id") or ""), str(s.get("name") or "")]
    for alias, info in (s.get("repos") or {}).items():
        out.append(str(alias))
        url = info.get("url") if isinstance(info, dict) else info
        if url:
            out.append(str(url).rstrip("/").rsplit("/", 1)[-1].removesuffix(".git"))
    return [n for n in out if n]


def _match(cands: list, project: str):
    """PURE. The sibling a name / id / repo alias / repo name means — case, space and
    punctuation insensitive («Studyportal» = repo alias of «Student Portal»); else a
    unique fragment of one project's names. None on a genuine miss or an ambiguity."""
    p = _key(project)
    if not p:
        return None
    for s in cands:
        if p in {_key(n) for n in _names(s)}:
            return s
    hits = [s for s in cands if any(p in _key(n) or (len(_key(n)) >= 4 and _key(n) in p) for n in _names(s))]
    return hits[0] if len(hits) == 1 else None


def miss_text(project: str, cands: list) -> str:
    """The tool's answer on a genuine miss: an error STRING listing every valid name
    (never a raised exception — no traceback in the logs)."""
    valid = "; ".join(
        f"{s.get('name')} (repo: {', '.join(str(a) for a in (s.get('repos') or {}))})" for s in cands) or "none"
    return f"Error: no project {project!r} in this workspace. Valid projects: {valid}"


def build(tenant_id: str, project_id: str, question: str = "") -> list:
    """The three read-only tools, closed over the step's tenant + project."""
    from langchain_core.tools import tool  # noqa: PLC0415

    from initiatives import cross_repo  # noqa: PLC0415
    cache: dict = {}
    every = all_siblings_on()

    def sibs() -> list:
        if "s" not in cache:
            if not tenant_id:
                cache["s"] = []
            elif every:   # every project of the workspace; branches resolved on first read
                cache["s"] = cross_repo.catalog(tenant_id, project_id, question or "")
            else:
                cache["s"] = cross_repo.siblings(tenant_id, project_id, "")
        return cache["s"]

    def pick(project: str):
        """(sibling, "") or (None, error text for the model)."""
        s = _match(sibs(), project)
        if s is None:
            log.info("sibling_tools_unknown_project", asked=str(project)[:80], known=len(sibs()))
            if not every:   # legacy (flag off) behaviour, byte for byte
                raise ValueError(f"unknown project {project!r}; use list_project_repos")
            return None, miss_text(project, sibs())
        if every and "_row" in s:
            key = "r:" + str(s["id"])
            if key not in cache:
                cache[key] = cross_repo.resolve(s["_row"], s.get("workspace_id") or "")
            if not cache[key]:
                return None, f"Error: project {s['name']!r} has no readable repository connected."
            return cache[key], ""
        return s, ""

    def branch_of(s: dict, alias: str) -> str:
        r = s["repos"][alias]
        return r["branch"] if isinstance(r, dict) else (s.get("default_branch") or "default")

    def alias_of(s: dict, repo: str) -> str:
        if repo in s["repos"]:
            return repo
        return next((a for a in s["repos"] if _key(a) == _key(repo)), next(iter(s["repos"])))

    @tool
    def list_project_repos() -> str:
        """List the OTHER repos of this project (read-only): project name, repo
        alias and the default branch they are read at. Use search_project_repo /
        read_project_repo_file on them BEFORE asking anyone about code that lives
        in another repo (a backend field name, an endpoint, a catalog value)."""
        return json.dumps([{"project": s["name"], "project_id": s["id"],
                            "repos": {a: branch_of(s, a) for a in s["repos"]}}
                           for s in sibs()], ensure_ascii=False)

    @tool
    def search_project_repo(project: str, pattern: str, file_glob: str = "*", repo: str = "") -> str:
        """grep -E a pattern in ANOTHER repo of this project (read-only, its default
        branch). project = name / id / repo alias from list_project_repos.
        Returns up to 40 {file, line, content} hits."""
        s, err = pick(project)
        if s is None:
            return err
        mgr = cross_repo.mirror(tenant_id, s)
        hits = mgr.search_files(alias_of(s, repo), pattern, file_glob or "*")[:_MAX_HITS]
        return json.dumps({"project": s["name"], "hits": hits}, ensure_ascii=False)

    @tool
    def read_project_repo_file(project: str, file_path: str, start_line: int = 0,
                               end_line: int = 0, repo: str = "") -> str:
        """Read a file of ANOTHER repo of this project (read-only, its default
        branch). project = name / id / repo alias from list_project_repos."""
        s, err = pick(project)
        if s is None:
            return err
        mgr = cross_repo.mirror(tenant_id, s)
        text, total = mgr.read_file_lines(alias_of(s, repo), file_path, max(1, start_line or 1),
                                          end_line or None)
        return f"[{s['name']} {file_path} — {total} lines]\n" + text[:_MAX_CHARS]

    return [list_project_repos, search_project_repo, read_project_repo_file]


def extend(tools: list, tenant_id: str, project_id: str, project: dict, question: str = "") -> list:
    """tools + the sibling read tools (never raises; tools unchanged on error).
    `question` (the step's task text) only ORDERS the list (named projects first)."""
    if not tenant_id or (project or {}).get("xrepo_mirror") \
            or not (project or {}).get("workspace_id"):
        return tools
    try:
        return list(tools) + build(tenant_id, project_id, question)
    except Exception as e:  # noqa: BLE001 — a missing extra tool never blocks a run
        log.warning("sibling_tools_build_failed", error=f"{type(e).__name__}: {str(e)[:200]}")
        return tools
