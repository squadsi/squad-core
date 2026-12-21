"""v2/agents/planning/planner_sibling_branch.py — make a sibling milestone's
IN-FLIGHT branch work VISIBLE to the planner (cross-project blindness root,
spec_fb6330dad6f04071 / session e162c4dd — MCP server across 3 projects).

Root (verified end-to-end 2026-09-30):
  When a spec fans across projects, each project's milestone plans against a
  clone/atlas built from the project's BASE branch (`read_file` →
  `ensure_repo(alias)` with NO branch → `default_branch`; the atlas has no
  branch column). A file that a SIBLING milestone of the SAME spec just created
  on its own in-flight branch (recorded in the v2 session's
  `branches_per_project` list-of-pairs) is therefore INVISIBLE to the planner of
  a dependent milestone in another project. The dependent milestone — e.g. a
  todo that must call the MCP server foundation a sibling just built — sees
  nothing to anchor on, emits an EMPTY plan, and terminal-fails
  `planner_blocked`. In spec_fb6330d, the blocked milestone was in a project
  whose own branch was EMPTY precisely because its real dependency lived on a
  sibling's branch. The customer answered a clarification, but Squad still
  couldn't reach into the other project's fresh work → the clarification was
  pointless.

The fix (this module): given the spec's `branches_per_project` and the current
project, gather the SIBLING projects' in-flight branches for THIS spec, list the
files each sibling JUST changed vs base (`git diff --name-only base...branch`),
and hand the planner a compact, clearly-labelled "sibling work already built in
this spec" block — plus small excerpts of the most relevant just-created files
read at the sibling's ref. Attached at the SAME `_planner_extra_parts` seam as
`planner_preread` / `reuse_existing` / `empty_plan_corrective`.

Bounded + fail-open by construction:
  - Only sibling projects with a NON-EMPTY branch are consulted.
  - Changed-file lists are name-only + capped; excerpts are byte/line/count
    capped; at most a few files are read (the ones most likely to be a new
    interface: server/route/handler/client/api/index files first).
  - Every git op is delegated to LocalRepoManager helpers that already fail
    open; any error at any layer → that sibling (or the whole block) is skipped
    and planning is UNCHANGED. Never raises.
  - A SINGLE-project spec has no siblings ⇒ "" ⇒ zero extra work / cost.

Flag: `planner_sibling_branch` (DB flag) / planner-sibling-branch (env
override). Default ON; OFF ⇒ byte-identical to prior behaviour.
"""
from __future__ import annotations

import re
from typing import Any

from observability.logging import get_logger

_log = get_logger("squadcode.planning.sibling_branch")

# Discovery/executor paths carry a `proj_<hex>/<label>/` locator prefix; git
# diff paths are already repo-relative, but strip defensively for display so we
# never invite the planner to copy a proj_<id>/… path (the #492 shape).
_PROJ_PREFIX = re.compile(r"^proj_[0-9a-f]+/(?:[^/]+/)?")

# Caps — keep the block small so it survives the per-milestone context clip
# (SQ_PLAN_CONTEXT_CHARS) and never balloons the planner prompt / cost.
_MAX_SIBLINGS = 4
_MAX_FILES_PER_SIBLING = 30
_MAX_EXCERPT_FILES = 4          # total files we actually READ (across siblings)
_MAX_EXCERPT_LINES = 80
_MAX_EXCERPT_BYTES = 3000
_MAX_TOTAL_EXCERPT_BYTES = 9000

# Files most likely to be the NEW interface a dependent todo must call. Ranked
# first so the few excerpts we read are the load-bearing ones.
_INTERFACE_HINTS = (
    "server", "route", "router", "handler", "controller", "endpoint",
    "client", "api", "index", "main", "app", "mcp", "tool", "schema",
    "__init__", "mod.rs", "lib.rs",
)


def _is_on(tenant_id: str = "") -> bool:
    """Flag gate: env override first, else the
    `planner_sibling_branch` DB flag, default ON. Never raises."""
    try:
        from flags import is_on  # noqa: PLC0415
        return is_on("planner_sibling_branch",
                     tenant_id=tenant_id or None, default=True)
    except Exception as e:  # noqa: BLE001 — flag service down ⇒ honour default ON
        _log.debug("sibling_branch flag lookup failed (defaulting ON): %s",
                   type(e).__name__)
        return True


def _sibling_branches(
    branches_per_project: Any, current_project_id: str,
) -> list[tuple[str, str]]:
    """From the spec's `branches_per_project` (a dict OR a list-of-[pid,branch]
    pairs — the on-wire shape), return [(project_id, branch), …] for every OTHER
    project that has a NON-EMPTY in-flight branch. Pure."""
    items: list[tuple[str, str]] = []
    if isinstance(branches_per_project, dict):
        items = [(str(k), str(v or "")) for k, v in branches_per_project.items()]
    elif isinstance(branches_per_project, list):
        for pair in branches_per_project:
            if isinstance(pair, (list, tuple)) and len(pair) >= 2:
                items.append((str(pair[0]), str(pair[1] or "")))
    out: list[tuple[str, str]] = []
    for pid, branch in items:
        if not pid or not branch:
            continue
        if pid == (current_project_id or ""):
            continue
        out.append((pid, branch))
    return out[:_MAX_SIBLINGS]


def _rank_files(paths: list[str]) -> list[str]:
    """Interface-ish files first (a dependent todo needs the callable surface),
    then the rest in stable order. Pure."""
    def _key(p: str) -> tuple[int, str]:
        low = p.lower()
        for i, hint in enumerate(_INTERFACE_HINTS):
            if hint in low:
                return (i, low)
        return (len(_INTERFACE_HINTS), low)
    return sorted(paths, key=_key)


def _display(path: str) -> str:
    return _PROJ_PREFIX.sub("", (path or "").strip())


async def build_sibling_branch_block(
    *,
    session: dict,
    all_projects: dict,
    branches_per_project: Any,
    current_project_id: str,
    tenant_id: str = "",
) -> str:
    """Return a '## Sibling work already built in THIS spec' block naming the
    files each sibling project just created/changed on its in-flight branch (+
    small excerpts of the most likely new interfaces), or "" when the flag is
    OFF / there are no siblings / nothing readable. NEVER raises.

    `branches_per_project` accepts either the dict form or the list-of-pairs
    on-wire form. `all_projects` is the `{project_id: project_dict}` map the
    pipeline already loaded (`_load_projects_json("projects")`)."""
    try:
        if not _is_on(tenant_id):
            return ""
        siblings = _sibling_branches(branches_per_project, current_project_id)
        if not siblings:
            return ""
        if not isinstance(all_projects, dict):
            return ""

        from identity.github_token import get_github_token  # noqa: PLC0415
        from workspace.local_repo import get_manager  # noqa: PLC0415

        sibling_sections: list[str] = []
        excerpt_budget_left = _MAX_TOTAL_EXCERPT_BYTES
        excerpt_files_left = _MAX_EXCERPT_FILES

        for pid, branch in siblings:
            proj = all_projects.get(pid) or {}
            repos = (proj or {}).get("repos") or {}
            if not repos:
                continue
            pname = (proj or {}).get("name", pid)
            base_branch = (proj or {}).get("branch") or None

            tok = ""
            try:
                _first_full = next(iter(repos.values()), "")
                tok = get_github_token(
                    tenant_id=tenant_id or "",
                    repo_full_name=str(_first_full or ""),
                )
            except Exception as e:  # noqa: BLE001 — token bridge miss ⇒ try unauth
                _log.debug("sibling token lookup failed for %s: %s",
                           pid, type(e).__name__)
                tok = ""

            try:
                mgr = get_manager(pid, repos, tok, tenant_id=tenant_id or "")
            except Exception as e:  # noqa: BLE001 — can't build manager ⇒ skip sibling
                _log.debug("sibling manager build failed for %s: %s",
                           pid, type(e).__name__)
                continue

            # Gather changed files across this sibling's repo aliases.
            # achanged_files_vs_base already fails open ([]) on any git error,
            # so no inner swallow is needed here.
            changed: list[tuple[str, str]] = []  # (alias, relpath)
            for alias in list(repos.keys()):
                files = await mgr.achanged_files_vs_base(
                    alias, branch, base_branch,
                    max_files=_MAX_FILES_PER_SIBLING,
                )
                for f in (files or []):
                    changed.append((alias, f))

            if not changed:
                continue

            ranked = _rank_files([f for _, f in changed])
            alias_of = {}
            for alias, f in changed:
                alias_of.setdefault(f, alias)

            lines = [
                f"### Project `{pname}` — branch `{branch}` "
                f"({len(ranked)} file(s) already built in this spec)",
                "These files were just CREATED/CHANGED by a sibling step of THIS "
                "same request, on its own in-flight branch. They are NOT yet on "
                "the base branch, so they will NOT appear in your atlas/pre-read "
                "for this project — but they DO exist and your work here likely "
                "depends on them. Anchor on the real names below; do NOT re-create "
                "them and do NOT claim the dependency is missing.",
            ]
            for f in ranked[:_MAX_FILES_PER_SIBLING]:
                lines.append(f"- `{_display(f)}`")

            # Read a couple of the most-interface-y files at the sibling's ref so
            # the planner sees the actual callable surface (bounded, best-effort).
            for f in ranked:
                if excerpt_files_left <= 0 or excerpt_budget_left <= 0:
                    break
                alias = alias_of.get(f, "")
                if not alias:
                    continue
                # read_file_at_ref already fails open ("") on any git error.
                content = mgr.read_file_at_ref(alias, f, f"origin/{branch}")
                if not content:
                    continue
                body_lines = content.splitlines()
                line_cut = len(body_lines) > _MAX_EXCERPT_LINES
                body = "\n".join(body_lines[:_MAX_EXCERPT_LINES])
                budget = min(_MAX_EXCERPT_BYTES, excerpt_budget_left)
                byte_cut = len(body) > budget
                body = body[:budget]
                marker = ""
                if line_cut:
                    marker = (
                        f"\n… (+{len(body_lines) - _MAX_EXCERPT_LINES} more "
                        f"lines on the sibling branch)"
                    )
                elif byte_cut:
                    marker = "\n… (truncated)"
                excerpt = body + marker
                excerpt_budget_left -= len(excerpt)
                excerpt_files_left -= 1
                lines.append(
                    f"\n#### `{_display(f)}` (from sibling branch `{branch}`)\n"
                    f"```\n{excerpt}\n```"
                )

            sibling_sections.append("\n".join(lines))

        if not sibling_sections:
            return ""

        return (
            "## Sibling work already built in THIS spec (other projects)\n"
            "This request spans multiple projects. The sections below list code "
            "a SIBLING step already built on its own in-flight branch — work "
            "your milestone may depend on but which is NOT on the base branch "
            "yet (so it is absent from your atlas / pre-read). Treat these as "
            "EXISTING: call/import/route to them by the real names shown, and "
            "never emit an empty plan or a 'dependency missing' block on account "
            "of code that is listed here.\n\n"
            + "\n\n".join(sibling_sections)
        )
    except Exception as e:  # noqa: BLE001 — never crash planning
        _log.warning("planner_sibling_branch skipped: %s: %s",
                     type(e).__name__, str(e)[:200])
        return ""


__all__ = ["build_sibling_branch_block"]
