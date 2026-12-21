"""Deterministic pre-read of the source files discovery identified — hand the
PLANNER the code instead of making it hunt for it. (P1.4 radical fix.)

Root cause it fixes (measured 2026-07-15 via /api/admin/experiment/replan-reasons):
the #1 planning re-run cause is the planner reaching planning WITHOUT the source
in context — discovery localizes the files but the planner only gets file NAMES
(atlas list), not contents. It then spends its round budget drafting prose/tests
instead of reading the files and correctly refuses ("can't diff code I never
read"). The existing one-shot "READ source FIRST" recovery retry (spec_pipeline
~2678) rescues ~80% — and THAT recovery retry IS the wasted re-plan we measured.

This injects the ACTUAL current contents of the discovery-identified files into
the planner context, so the planner cannot refuse for lack of source and does
not spend a round hunting. Bounded, best-effort — never raises into the planning
path.

2026-09-12: DEFAULT ON + PATH-PREFIX FIX (the real root cause). The flag was
already global=on via a DB row since 2026-07-16 — but it SILENTLY returned "" for
most specs, so planners stayed blind (burning 15-40 rounds, then blocking with
"analysis didn't include the code" — the #1 "revising"/spec-death cause, confirmed
on live data). Why silent: discovery writes evidence paths as
``proj_<id>/<alias>/<repo-relative>`` (e.g. ``proj_27940../v1API/MAS.APII/X.cs``),
but ``LocalRepoManager.read_file(alias, path)`` wants a REPO-RELATIVE path — so
``repo/proj_.../v1API/MAS.APII/X.cs`` never existed → FileNotFoundError → skipped.
Only a ``discovery_root_cause.file`` (already repo-relative) ever read. The fix:
``_candidate_relpath`` strips the ``proj_<id>/`` + leading alias segment before
read. (Default is also pinned ON so it survives a DB-row removal.)
"""
from __future__ import annotations

import re

from observability.logging import get_logger

_log = get_logger("squadcode.planner_preread")

# Discovery evidence paths carry a ``proj_<hex>/`` id prefix (+ the repo alias as
# the next segment); read_file wants the repo-relative remainder.
_PROJ_PREFIX = re.compile(r"^proj_[0-9a-f]+/")


def _candidate_relpaths(raw_path: str, alias: str) -> list[str]:
    """Ordered repo-relative paths to TRY for ``read_file`` on ``alias`` — the
    caller reads the first that resolves. Discovery evidence is shaped
    ``proj_<id>/<repo-label>/<relpath>``; a root-cause/token path is already
    repo-relative. Pure.

    2026-09-14 root fix: the OLD single-return stripped the ``<repo-label>``
    segment ONLY when it exactly matched a ``project.repos`` key. Discovery's
    label (e.g. ``Studyportal``) frequently differs from the project's repos
    alias key → the label was NOT stripped → ``read_file`` got
    ``Studyportal/src/...`` → FileNotFoundError → silently skipped → the planner
    reached planning BLIND and confabulated "I have not read <file>" after
    burning the whole round budget (live: spec_75851215, cert-download milestone).
    Now: when the ``proj_<id>/`` prefix WAS present, the 2nd segment is ALWAYS the
    repo label, so strip it UNCONDITIONALLY (not only on alias match); a wrong
    guess merely 404s and the next candidate is tried. A path with no ``proj_``
    prefix (root-cause / already-relative) is left intact. NOTE: the stripped
    relpath is repo-AGNOSTIC, so in a multi-repo project two repos could both hold
    the same relpath — the caller must try the repo matching the evidence LABEL
    FIRST (see ``_aliases_label_first``) so a cross-repo fallback only fires when
    the intended repo genuinely lacks the file."""
    raw = (raw_path or "").strip()
    had_proj = bool(_PROJ_PREFIX.match(raw))
    p = _PROJ_PREFIX.sub("", raw).lstrip("/")
    out: list[str] = []

    def _push(x: str) -> None:
        x = (x or "").lstrip("/")
        if x and x not in out:
            out.append(x)

    if had_proj:
        # evidence shape: proj_<id>/<repo-label>/<relpath> → drop the 2nd segment
        parts = p.split("/", 1)
        if len(parts) == 2:
            _push(parts[1])
    if alias and p.startswith(alias + "/"):
        _push(p[len(alias) + 1:])  # legacy alias-match strip (redundant on match)
    _push(p)                       # proj-stripped remainder / original relpath
    return out


def _evidence_label(raw_path: str) -> str:
    """The discovery repo-label (2nd segment) of a ``proj_<id>/<label>/<rel>``
    evidence path, else "" (root-cause / already-relative). Pure."""
    raw = (raw_path or "").strip()
    if not _PROJ_PREFIX.match(raw):
        return ""
    p = _PROJ_PREFIX.sub("", raw).lstrip("/")
    parts = p.split("/", 1)
    return parts[0] if len(parts) == 2 else ""


def _aliases_label_first(raw_path: str, aliases: list[str], repos: dict) -> list[str]:
    """``aliases`` reordered so the repo matching this evidence path's LABEL is
    tried FIRST. Since the stripped relpath is repo-agnostic, trying aliases in
    dict order could read a same-named file from the WRONG repo and inject it as
    authoritative (fable 2026-09-14); matching the label first makes a cross-repo
    read a genuine fallback only. A label matches an alias when it equals the
    alias key OR the repo full-name's last segment (``org/<label>``). Pure."""
    label = _evidence_label(raw_path)
    if not label:
        return list(aliases)

    def _matches(a: str) -> bool:
        if a == label:
            return True
        full = str((repos or {}).get(a) or "")
        return full.split("/")[-1] == label or full.endswith("/" + label)

    preferred = [a for a in aliases if _matches(a)]
    rest = [a for a in aliases if a not in preferred]
    return preferred + rest

_MAX_FILES = 8
# Kept MODEST on purpose (fable 2026-09-14): the whole planner `context` is
# HEAD-clipped to SQ_PLAN_CONTEXT_CHARS (16k, unified.py) and this pre-read block
# sits AHEAD of the verbatim-contract / atlas / cross-todo-CONTRACTS blocks — a
# fat pre-read would push those past the clip and vanish on exactly the
# evidence-rich specs it targets. So pre-read gives the file HEAD; the block tells
# the planner to read the REST of a truncated file itself (one bounded round)
# rather than us injecting whole files and starving the contract grounding.
# (Raising the 16k clip is a separate, measured change — not smuggled in here.)
_MAX_LINES = 120
_MAX_TOTAL_BYTES = 24000


def _candidate_files(session: dict) -> list[str]:
    """Ordered, de-duplicated candidate repo-relative paths from discovery
    grounding: root-cause file first, then component-inventory evidence files,
    then design-grounding token files. Pure — never raises."""
    data = (session.get("data") if isinstance(session, dict) else None) or {}
    out: list[str] = []
    seen: set[str] = set()

    def _add(p) -> None:
        p = str(p or "").strip().lstrip("/")
        if not p or p in seen or len(p) > 300:
            return
        seen.add(p)
        out.append(p)

    rc = data.get("discovery_root_cause")
    if isinstance(rc, dict):
        _add(rc.get("file"))

    for c in (data.get("discovery_component_inventory") or []):
        if not isinstance(c, dict):
            continue
        for ev in (c.get("evidence") or []):
            if isinstance(ev, dict):
                _add(ev.get("file"))
            elif isinstance(ev, str):
                _add(ev)

    dg = data.get("discovery_design_grounding")
    if isinstance(dg, dict):
        for p in (dg.get("tokens_file_paths") or []):
            _add(p)

    return out


async def build_source_preread_block(
    *, session: dict, project: dict, project_id: str, tenant_id: str = "",
) -> str:
    """Return a bounded '## Source files — pre-read for you' block (real current
    contents of the discovery-identified files), or "" when the flag is OFF,
    there are no candidates, or nothing could be read. Never raises."""
    try:
        from flags import is_on
        if not is_on("planner_preread", tenant_id=tenant_id or None, default=True):
            return ""
    except Exception:
        return ""

    try:
        cands = _candidate_files(session)
        if not cands:
            return ""
        repos = (project or {}).get("repos") or {}
        if not repos:
            return ""

        from identity.github_token import get_github_token
        from workspace.local_repo import get_manager

        tok = ""
        try:
            _first_full = next(iter(repos.values()), "")
            tok = get_github_token(tenant_id=tenant_id or "", repo_full_name=str(_first_full or ""))
        except Exception:
            tok = ""

        mgr = get_manager(project_id, repos, tok, tenant_id=tenant_id or "")
        aliases = list(repos.keys())
        for alias in aliases:
            try:
                await mgr.aensure_repo(alias)
            except Exception:
                pass  # a repo that won't clone is simply skipped on read

        blocks: list[str] = []
        total = 0
        for path in cands[:_MAX_FILES]:
            if total >= _MAX_TOTAL_BYTES:
                break
            content = ""
            # Try the repo whose LABEL matches this evidence path FIRST, so a
            # same-named file in another repo is a genuine fallback, never a
            # silent wrong-repo inject (fable 2026-09-14).
            for alias in _aliases_label_first(path, aliases, repos):
                # normalise the discovery path to repo-relative for THIS alias
                # (evidence is proj_<id>/<label>/<relpath>; read_file wants the
                # relpath). Try each candidate shape; without this the read
                # silently 404s on a label≠alias mismatch → planner blind.
                for rel in _candidate_relpaths(path, alias):
                    try:
                        content = mgr.read_file(alias, rel)
                    except Exception:
                        content = ""
                    if content:
                        break
                if content:
                    break
            if not content:
                continue
            # Budget the BODY first, then append the truncation marker OUTSIDE the
            # slice — a byte-cap slice must never be able to delete the marker the
            # planner keys "read the rest of this file" on (fable 2026-09-14).
            lines = content.splitlines()
            budget = max(0, _MAX_TOTAL_BYTES - total)
            line_cut = len(lines) > _MAX_LINES
            body = "\n".join(lines[:_MAX_LINES])
            byte_cut = len(body) > budget
            body = body[:budget]
            if line_cut:
                marker = f"\n… (+{len(lines) - _MAX_LINES} more lines — read the rest of this file if you need them)"
            elif byte_cut:
                marker = "\n… (truncated — read the rest of this file if you need them)"
            else:
                marker = ""
            excerpt = body + marker
            total += len(excerpt)
            blocks.append(f"### `{path}`\n```\n{excerpt}\n```")

        if not blocks:
            return ""
        return (
            "## Source files — PRE-READ FOR YOU (plan diffs against THESE)\n"
            "Below are the ACTUAL current contents of the files discovery "
            "identified for this task — you HAVE read them; do not claim you "
            "haven't. Plan your diffs directly against them, and do NOT draft "
            "tests or sample code — output plan diffs only.\n"
            "If a file below is TRUNCATED (it shows '… (+N more lines)') and the "
            "method/handler you need is not in the shown part, read the REST of "
            "THAT file before planning. Otherwise do not re-read files already "
            "shown here.\n\n" + "\n\n".join(blocks)
        )
    except Exception as exc:  # noqa: BLE001
        _log.warning("planner_preread skipped: %s: %s",
                     type(exc).__name__, str(exc)[:200])
        return ""
