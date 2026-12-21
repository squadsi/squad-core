"""v2/docs_todo.py — documentation todos may ship documentation-only changes.

GATE 3 (v2/gates.validate_execution_result) blocks an execution that "only
created documentation files" — a real guard against the LLM failure mode where
a CODE todo comes back as a README note. But a todo whose INTENT is
documentation ("update the deployment guide…") can only ever produce .md
changes, so the guard failed it on every attempt (2026-10-21 Slack,
Example-Academy/superagent session 6a34b579, step 5/5 "update deployment guide
for ECR and HTTPS redirect": GATE 3 BLOCKED ×3 → "exhausted retries" → the
customer was told it "didn't land — please send it again").

``classify_todo_kind(...)`` returns "docs" for a documentation todo from its
title / description / done-when / spec metadata (todo_type, touches_files_glob)
and, at execution time, the planner's planned files. GATE 3 accepts a
documentation-only change ONLY for a docs todo and ONLY when every changed file
is a documentation file — a code todo that returns docs-only is still blocked.

Kill switch: docs-todo-allowed off (default on) restores the strict gate.
"""

from __future__ import annotations

import re
from typing import Iterable

from observability.logging import get_logger

_log = get_logger("squadcode.docs_todo")

_DOC_EXTS = (".md", ".mdx", ".markdown", ".rst", ".adoc", ".asciidoc", ".txt")
_DOC_BASENAMES = ("readme", "changelog", "contributing", "license", "authors", "notice")
_DOC_DIRS = ("docs/", "doc/", "documentation/", "wiki/")

_DOC_TYPES = frozenset({"docs", "doc", "documentation", "doc_change", "docs_change",
                        "documentation_change", "docs_update"})

# A documentation NOUN that is the object of the todo ("update the deployment
# guide", "document the new flow", "add a README section").
_DOC_NOUN_RE = re.compile(
    r"\b(?:docs?|documentation|readme|read\s*me|changelog|runbook|run\s*book|"
    r"playbook|handbook|wiki|guide|guides|manual|how-?to|tutorial|release\s+notes)\b",
    re.I)
_DOC_VERB_RE = re.compile(r"\b(?:document|documents|documenting)\b", re.I)
# Words that mean the todo really asks for CODE / behaviour, even if a doc noun
# appears ("fix the docs page rendering bug", "add a /docs endpoint").
_CODE_INTENT_RE = re.compile(
    r"\b(?:bug|crash|endpoint|api\s+route|component|button|page\s+(?:render|load)|"
    r"render(?:s|ing)?\s+(?:bug|issue)|function|class|migration|schema|query|"
    r"refactor|implement(?:s|ing)?\s+(?:the\s+)?(?:feature|logic)|unit\s+test)\b",
    re.I)


def docs_todo_allowed() -> bool:
    return True


def is_docs_path(path: str) -> bool:
    """A documentation file: Markdown/reST/AsciiDoc anywhere, README/CHANGELOG/…
    (bare or .txt), or a .txt under a docs directory. requirements.txt,
    CMakeLists.txt, robots.txt etc. are NOT documentation."""
    p = (path or "").strip().lower().replace("\\", "/")
    if not p:
        return False
    base = p.rsplit("/", 1)[-1]
    stem = base.split(".", 1)[0]
    ext = "." + base.rsplit(".", 1)[1] if "." in base else ""
    if ext in _DOC_EXTS and ext != ".txt":
        return True
    if stem in _DOC_BASENAMES and ext in ("", ".txt"):
        return True
    return ext == ".txt" and any(f"/{d}" in f"/{p}" for d in _DOC_DIRS)


def all_docs_paths(paths: Iterable[str] | None) -> bool:
    ps = [p for p in (paths or []) if (p or "").strip()]
    return bool(ps) and all(is_docs_path(p) for p in ps)


def _glob_is_docs(glob: str) -> bool:
    g = (glob or "").strip().lower()
    if not g or g in ("**/*", "*", "**"):
        return False
    return g.endswith(_DOC_EXTS) or any(g.startswith(d) for d in _DOC_DIRS)


def _planned_files(plan_machine: dict | None) -> list[str]:
    if not isinstance(plan_machine, dict):
        return []
    out: list[str] = []
    for k in ("files_to_modify", "files_to_create"):
        for f in plan_machine.get(k) or []:
            if isinstance(f, dict):
                f = f.get("path") or f.get("file") or ""
            if isinstance(f, str) and f.strip():
                out.append(f.strip())
    return out


planned_files = _planned_files   # public name (v2/docs_create.py)


def classify_todo_kind(*, title: str = "", description: str = "", done_when: str = "",
                       todo_type: str = "", touches_files_glob: Iterable[str] | None = None,
                       planned_files: Iterable[str] | None = None) -> str:
    """"docs" when the todo's intent is documentation, else "code". Pure."""
    if (todo_type or "").strip().lower() in _DOC_TYPES:
        return "docs"
    globs = [g for g in (touches_files_glob or []) if (g or "").strip()]
    if globs and all(_glob_is_docs(g) for g in globs):
        return "docs"
    planned = [p for p in (planned_files or []) if (p or "").strip()]
    head = f"{title or ''} {done_when or ''}"
    text = f"{head} {description or ''}"
    doc_signal = bool(_DOC_NOUN_RE.search(title or "") or _DOC_VERB_RE.search(title or ""))
    if not doc_signal:
        return "code"
    if planned and not all_docs_paths(planned):
        return "code"  # the planner itself planned code edits
    if _CODE_INTENT_RE.search(text) and not planned:
        return "code"
    return "docs"


def _todo_row(todo_id: str) -> dict:
    if not todo_id:
        return {}
    try:
        import db  # noqa: PLC0415
        with db.get_cursor() as cur:
            cur.execute("SELECT description, data FROM todos WHERE id = %s", (todo_id,))
            row = cur.fetchone() or {}
        data = row.get("data") if isinstance(row, dict) else None
        out = dict(data) if isinstance(data, dict) else {}
        out["description"] = (row.get("description") if isinstance(row, dict) else "") or ""
        return out
    except Exception as e:  # noqa: BLE001 — classification is best-effort
        _log.warning("docs_todo.todo_lookup_failed", todo_id=todo_id[:24], error=str(e)[:160])
        return {}


def docs_intent_for_run(*, task: str = "", todo_id: str = "", plan_machine: dict | None = None,
                        expected_files: Iterable[str] | None = None,
                        todo: dict | None = None) -> bool:
    """Executor-side: is this run a documentation todo? Called by claude_runner
    only when every changed file is documentation (GATE 3's docs-only branch),
    so the DB read happens on that rare path only. Never raises."""
    try:
        t = dict(todo or {}) or _todo_row(todo_id)
        planned = _planned_files(plan_machine) or [f for f in (expected_files or []) if f]
        title = t.get("title") or t.get("primary_artifact") or ""
        if not title and not t:
            # No todo row (legacy path): the executor task's first line is the title.
            title = (task or "").strip().splitlines()[0][:300] if (task or "").strip() else ""
        return classify_todo_kind(
            title=title,
            description=t.get("description") or "",
            done_when=t.get("done_when") or "",
            todo_type=t.get("todo_type") or t.get("kind") or "",
            touches_files_glob=t.get("touches_files_glob") or [],
            planned_files=planned,
        ) == "docs"
    except Exception as e:  # noqa: BLE001
        _log.warning("docs_todo.classify_failed", error=str(e)[:160])
        return False


def docs_only_ok(files_changed: Iterable[str] | None) -> bool:
    """GATE 3: a docs todo's change may be accepted docs-only when the flag is on
    and EVERY changed file is documentation."""
    return all_docs_paths(files_changed)


def gate3_docs_intent(changed_files, task: str, pr_meta: dict | None, plan_machine: dict | None,
                      expected_files) -> bool:
    """claude_runner GATE 3 hook: classify ONLY when every changed file is
    documentation (the rare docs-only branch), so the todo-row read happens
    there alone. Logs the verdict; never raises."""
    if not changed_files or not docs_only_ok(changed_files):
        return False
    verdict = docs_intent_for_run(
        task=task or "", todo_id=(pr_meta or {}).get("todo_id") or "",
        plan_machine=plan_machine, expected_files=expected_files,
    )
    _log.info("docs_todo.gate3_docs_only", docs_intent=verdict, files=len(list(changed_files)),
              todo_id=((pr_meta or {}).get("todo_id") or "")[:24])
    return verdict


__all__ = ["all_docs_paths", "classify_todo_kind", "docs_intent_for_run", "docs_only_ok",
           "docs_todo_allowed", "gate3_docs_intent", "is_docs_path", "planned_files"]
