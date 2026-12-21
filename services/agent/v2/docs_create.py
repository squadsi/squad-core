"""v2/docs_create.py — a documentation step may CREATE the documentation file its
plan names.

Live case 2026-11-09 (S-9GPC11 step 2, todo_11353e68d5604b71, Acme "Auth
Server"): the customer asked for a file explaining every Stripe value. The plan
had exactly one file, `docs/STRIPE.md` (files_to_create). The executor's
write_file tool refused EVERY new .md file (a hard-coded rule from 2026-04-13,
no flag): 3 attempts, 19 refusals, 0 files -> "Step 2 of 2 — not done".
The 2026-10-21 docs-todo fix (v2/docs_todo.py) only relaxed GATE 3, never this
write-time rule, so a docs step could EDIT an existing .md but never CREATE one.

Decision for a NEW Markdown file (flag on):
  * the plan names the path (machine_plan files_to_create / files_to_modify, or
    the executor's expected files)                          -> allowed;
  * README* / noise names (SUMMARY.md, NOTES.md, CHANGES.md, IMPLEMENTATION*.md,
    TODO.md ...) not named by the plan                      -> refused (as before);
  * a documentation step (v2/docs_todo: spec/planner mark it as docs, or the
    planned files are all documentation) WITHOUT a planned file list
                                                             -> allowed;
  * anything else (a code step's stray .md, a docs step writing a file its
    plan does not list)                                      -> refused (as before).
A whole-file overwrite of an EXISTING README is refused unless the plan names
it (targeted patches keep working).

Flag off -> the legacy rule byte for byte (every new .md refused; README
overwrite allowed). Pure helpers + one best-effort classification per run;
never raise.
"""
from __future__ import annotations

import os
import re
from typing import Iterable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.docs_create")

_OFF = ("0", "off", "false", "no")

# Stray "report" files an LLM likes to drop next to a code change.
_NOISE_RE = re.compile(
    r"^(?:summary|notes?|changes?|changes[_-]?summary|implementation(?:[_-].*)?|"
    r"todos?|plan|progress|report|fix(?:es)?|work[_-]?log|scratch|output|results?|"
    r"pr[_-]?(?:description|summary|body)|commit[_-]?message)\.md$",
    re.I)
_README_RE = re.compile(r"^readme(?:\.[a-z0-9_-]+)?\.md$", re.I)


def enabled() -> bool:
    return True


def norm(path: str) -> str:
    p = str(path or "").strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return re.sub(r"/{2,}", "/", p.lstrip("/")).lower()


def _base(path: str) -> str:
    return norm(path).rsplit("/", 1)[-1]


def is_noise(path: str) -> bool:
    return bool(_NOISE_RE.match(_base(path)))


def is_readme(path: str) -> bool:
    return bool(_README_RE.match(_base(path)))


def planned_paths(plan_machine: Optional[dict], expected_files: Iterable[str] | None = None) -> list[str]:
    from v2 import docs_todo as _dt  # noqa: PLC0415
    out: list[str] = []
    for p in list(_dt.planned_files(plan_machine)) + [f for f in (expected_files or []) if isinstance(f, str)]:
        n = norm(p)
        if n and n not in out:
            out.append(n)
    return out


def build_context(*, task: str = "", todo_id: str = "", plan_machine: Optional[dict] = None,
                  expected_files: Iterable[str] | None = None, todo: Optional[dict] = None) -> dict:
    """Per-run context for the write tool. Nothing is read here: the docs-step
    verdict (one todo-row read) is computed only when a new, unplanned .md is
    actually written (docs_step()), then cached. Never raises."""
    # plan_machine / expected_files are kept by reference: the plan-verify repair may
    # add files_to_create after this point, and the write rule reads the plan as it is then.
    return {"plan_machine": plan_machine, "expected_files": expected_files, "task": task or "",
            "todo": todo, "docs_step": None, "todo_id": todo_id or ""}


def docs_step(ctx: Optional[dict]) -> bool:
    """Is this run a documentation step (v2/docs_todo)? Cached on ctx. Never raises."""
    c = ctx if isinstance(ctx, dict) else {}
    if c.get("docs_step") is not None:
        return bool(c["docs_step"])
    verdict = False
    try:
        from v2 import docs_todo as _dt  # noqa: PLC0415
        verdict = bool(_dt.docs_intent_for_run(
            task=c.get("task") or "", todo_id=c.get("todo_id") or "", plan_machine=c.get("plan_machine"),
            expected_files=c.get("expected_files"), todo=c.get("todo")))
    except Exception as e:  # noqa: BLE001
        _log.warning("docs_create.docs_step_failed", error=str(e)[:160])
    if isinstance(ctx, dict):
        ctx["docs_step"] = verdict
    return verdict


def _planned(ctx: Optional[dict]) -> list[str]:
    c = ctx or {}
    if c.get("planned") is not None:
        return [norm(p) for p in c.get("planned") or []]
    return planned_paths(c.get("plan_machine"), c.get("expected_files"))


def decide_new_md(path: str, ctx: Optional[dict]) -> tuple[bool, str]:
    """(allowed, why) for creating a NEW .md file."""
    if not enabled():
        return False, "legacy_block"
    c = ctx or {}
    planned = _planned(c)
    p = norm(path)
    if p and p in planned:
        return True, "planned"
    if is_readme(p):
        return False, "readme_unplanned"
    if is_noise(p):
        return False, "noise_unplanned"
    from v2 import docs_todo as _dt  # noqa: PLC0415
    if not planned and _dt.is_docs_path(p) and docs_step(c):
        return True, "docs_step"
    return False, "unplanned"


def readme_overwrite_blocked(path: str, ctx: Optional[dict], *, exists: bool, whole_file: bool) -> bool:
    """A whole-file overwrite of an EXISTING README the plan does not name."""
    if not (exists and whole_file and is_readme(path) and enabled()):
        return False
    return norm(path) not in _planned(ctx)


def new_md_refusal(path: str, why: str) -> str:
    """The tool result the model reads (it says WHY, so it does not retry)."""
    if why == "legacy_block":
        return f"⛔ BLOCKED: Do not create documentation files (.md). Write actual code changes only. File: {path}"
    if why == "readme_unplanned":
        return (f"⛔ BLOCKED: creating `{path}` is refused — a README is only written when the plan "
                f"lists it. Do NOT retry this file; make the planned change instead.")
    if why == "noise_unplanned":
        return (f"⛔ BLOCKED: `{path}` looks like a summary/notes file that is not part of the plan — "
                f"never write a report of your work into the repo. Do NOT retry; write only the planned files.")
    return (f"⛔ BLOCKED: creating the new documentation file `{path}` is refused — it is not one of "
            f"the plan's files. Do NOT retry it; write only the files the plan lists.")


def readme_refusal(path: str) -> str:
    return (f"⛔ BLOCKED: replacing the whole of `{path}` is refused — the plan does not list it. "
            f"Do NOT retry this overwrite; if a README change is really needed, make a small targeted "
            f"edit (old_str/new_str) or leave it.")


def log_allowed(path: str, why: str, todo_id: str = "") -> None:
    _log.info("docs_create.allowed", path=str(path)[:160], why=why, todo_id=(todo_id or "")[:24])


def write_guard(path: str, full: str, inputs: Optional[dict], bctx: Optional[dict]) -> str:
    """claude_runner write_file: the refusal text for a new .md / an unplanned README
    overwrite, "" = allowed. Flag off = the legacy new-.md block only."""
    if not path.lower().endswith(".md"):
        return ""
    ctx = bctx.get("docs_create") if isinstance(bctx, dict) else None
    exists = os.path.isfile(full)
    if not exists:
        ok, why = decide_new_md(path, ctx)
        if ok:
            log_allowed(path, why, (ctx or {}).get("todo_id") or "")
            return ""
        _log.info(f"[write_file] BLOCKED new .md file: {path}", why=why)
        return new_md_refusal(path, why)
    if readme_overwrite_blocked(path, ctx, exists=exists, whole_file=(inputs or {}).get("old_str") is None):
        _log.info(f"[write_file] BLOCKED README overwrite: {path}")
        return readme_refusal(path)
    return ""


__all__ = ["build_context", "decide_new_md", "docs_step", "enabled", "is_noise", "is_readme",
           "log_allowed", "new_md_refusal", "norm", "planned_paths", "readme_overwrite_blocked",
           "readme_refusal", "write_guard"]
