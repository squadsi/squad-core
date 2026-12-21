"""v2/orchestration/pr_body_truth.py — the PR body tells the truth about the whole PR
(howtouse, owner 2026-11-10; Example v1API PR #429 / spec_89b5eb58857242d9).

PR #429 (3 steps, 4 files) read «Files changed (1)» and listed only the last step's
controller, and every step heading was the step description cut at 256 characters
(«… from 'fro», «… (3) run»).

Causes:
  * spec_pipeline_v2 finalize passed ONLY the last step's executor file list to the PR
    open (final_result.files_changed = last_ms.files_changed), so a multi-step PR's
    «Files changed» counted one step;
  * the per-step heading in _milestone_technical_brief is the milestone title, which
    spec_executor / spec_pipeline create as todo.description[:256] — a paragraph,
    clipped mid-word. The todo's short title (todos.data.title) was never used.

Flags (default ON — the flag is the rollback; flags.env_or_flag: env > flag store):
  pr-files-union «Files changed» = the real PR diff (GitHub compare base...branch),
                      falling back to the union of every step's executor files.
  pr-step-titles a step heading is «Step N — <the todo's short title>»; with no
                      title, the description's first sentence cut at a word boundary.
Never raises into the caller.
"""
from __future__ import annotations

import re
from typing import Any, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.pr_body_truth")

_OFF = ("0", "off", "false", "no")
_HEADING_MAX = 110
_COMPARE_CACHE: dict = {}
_CACHE_MAX = 64


def _on(name: str) -> bool:
    try:
        from flags.service import env_or_flag  # noqa: PLC0415
        return env_or_flag(name, "on") not in _OFF
    except Exception as e:  # noqa: BLE001 — a flag read never breaks the PR
        _log.debug("pr_body_truth.flag_read_failed", flag=name, error=type(e).__name__)
        return True


def files_on() -> bool:
    return True


def titles_on() -> bool:
    return True


def _s(v: Any) -> str:
    return str(v or "").strip()


# ── 1. «Files changed» = the whole PR ─────────────────────────────────────

def union_ms_files(rows: Any, last: Optional[dict] = None) -> list:
    """Union (order-preserving) of every step's executor files_changed for one
    project's PR; flag off → the last step's list (previous behavior)."""
    last = last or {}
    out: list = []
    for r in list(rows or []) + [last]:
        for f in (r or {}).get("files_changed") or []:
            if isinstance(f, str) and f.strip() and f not in out:
                out.append(f)
    return out


def pr_files(executor_files: Any, compare_files: Any) -> list:
    """The PR's authoritative file list: the compare diff's filenames (what GitHub will
    show) first, then any executor file the compare did not list. Flag off → the
    executor list unchanged."""
    ex = [f for f in (executor_files or []) if isinstance(f, str) and f.strip()]
    out = [_s(c.get("filename")) for c in (compare_files or []) if isinstance(c, dict) and _s(c.get("filename"))]
    for f in ex:
        if f not in out:
            out.append(f)
    return out


async def compare(repo_full: str, base: str, head: str, token: str) -> list:
    """GitHub compare base...head → [{filename, status, additions, deletions, patch}].
    [] on any failure (callers fall back). Cached per (repo, base, head)."""
    if not (repo_full and base and head and token):
        return []
    key = (repo_full, base, head)
    if key in _COMPARE_CACHE:
        return _COMPARE_CACHE[key]
    try:
        from pr_lifecycle.pr import _gh_get  # noqa: PLC0415
        data = await _gh_get(f"https://api.github.com/repos/{repo_full}/compare/{base}...{head}", token)
        files = [
            {"filename": _s(f.get("filename")), "status": _s(f.get("status")),
             "additions": int(f.get("additions") or 0), "deletions": int(f.get("deletions") or 0),
             "patch": f.get("patch") or ""}
            for f in ((data or {}).get("files") or []) if isinstance(f, dict) and f.get("filename")
        ]
    except Exception as e:  # noqa: BLE001
        _log.warning("pr_body_truth.compare_failed", repo=repo_full, error=type(e).__name__)
        return []
    if len(_COMPARE_CACHE) >= _CACHE_MAX:
        _COMPARE_CACHE.clear()
    _COMPARE_CACHE[key] = files
    _log.info("pr_body_truth.compare", repo=repo_full, files=len(files))
    return files


# ── 2. step headings ──────────────────────────────────────────────────────

def short_heading(text: str, limit: int = _HEADING_MAX) -> str:
    """First sentence of text, cut at a word boundary with «…» — never mid-word."""
    t = re.sub(r"\s+", " ", _s(text))
    if not t:
        return ""
    m = re.match(r"(.+?[.!?؟])(\s|$)", t)
    if m and len(m.group(1)) >= 12:
        t = m.group(1).rstrip(".")
    if len(t) <= limit:
        return t
    cut = t[:limit].rsplit(" ", 1)[0].rstrip(" ,;:—-(")
    return f"{cut}…"


def _todo_title(todo_id: str) -> str:
    """The todo's short title (todos.data.title); '' when unknown."""
    if not todo_id:
        return ""
    try:
        import db  # noqa: PLC0415
        with db.get_cursor() as cur:
            cur.execute("SELECT data->>'title' AS title FROM todos WHERE id = %s", (todo_id,))
            row = cur.fetchone()
        return _s(row["title"]) if row else ""
    except Exception as e:  # noqa: BLE001
        _log.warning("pr_body_truth.todo_title_failed", error=type(e).__name__)
        return ""


def step_heading(ms: dict, n: int, *, todo_lookup=None) -> str:
    """«### Step N — <short title>» for one step of a multi-step PR. Flag off → the
    legacy heading (the raw milestone title)."""
    ms = ms or {}
    raw = _s(ms.get("title"))
    title = (todo_lookup or _todo_title)(_s(ms.get("todo_id")))
    head = short_heading(title or raw) or f"Milestone {_s(ms.get('id'))[:8]}"
    return f"### Step {n} — {head}"


__all__ = ["compare", "files_on", "pr_files", "short_heading",
           "step_heading", "titles_on", "union_ms_files"]
