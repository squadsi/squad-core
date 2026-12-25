"""v2/step_evidence.py — a plan step counts as delivered only with its «Done when» evidence (judges' page, 25 Dec 2026).

The incident: an Arabic request «أضف نقطة نهاية GET /books/count تعيد عدد الكتب، وأضف اختبارًا لها» got a 3-step plan
whose step 2 was «إضافة اختبار آلي…» (Done when: the suite passes «وفيها الاختبار الجديد» — with the new test in it).
Step 2 ended «❌ not done» (the planner found nothing to change), the pull request held only app.py and README.md,
and the run still ended «verified», «Requested items: 2/2 delivered»: the request-item check accepted evidence lines
from app.py for the «add a test» item, and nothing compared the plan's steps with the change.

At the finalize «ready» gate (agent/ci/preflight._ready_gates, after the request-item check and its repair), every
plan step is checked against the change:

  • a step that asks for a NEW test (title / description / Done when, English or Arabic) needs a test file
    (tests/…, test_*.py, *_test.go, *.test.ts, …) added or changed in the diff;
  • every file a Done-when names (README.md, src/app.py, …) must be in the diff (unless the line says it stays
    unchanged);
  • every command a Done-when names in backticks (`python -m pytest`, `npm test`, `go test ./...`, `ruff check`, …)
    must have run and passed in Squad's gates (test commands → the repo-tests gate green; lint / type commands → the
    static-check gate clean; build commands → the build, already green here). A named command none of the gates
    ran is not proven;
  • a step that ended failed («❌ Step N of M — not done») is not delivered unless the evidence its Done-when names
    is now in the change (a later repair wrote it).

Any unproven step → «plan steps» red → the success gate keeps the PR a draft with «NOT ready» and the reason
(v2/orchestration/gate_checks.py). Off: SQ_STEP_EVIDENCE=off. PURE except run(). Never raises.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from typing import Any, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.step_evidence")

GREEN, RED, NONE, OFF = "green", "red", "none", "off"
_OFF = ("0", "off", "false", "no")


def enabled() -> bool:
    return (os.getenv("SQ_STEP_EVIDENCE", "on") or "on").strip().lower() not in _OFF


# ── what a step asks for ─────────────────────────────────────────────────────────────────────────────────────────
_EN_MOD = r"(?:a|an|one|the|some|more|new|unit|integration|regression|automated|automatic|e2e|end-to-end|focused|" \
          r"failing|pytest|jest|vitest|small|dedicated|separate|matching|corresponding|its|own)"
_EN_NEW_TEST = re.compile(
    r"\b(?:add|adds|added|adding|write|writes|wrote|written|writing|create|creates|created|creating|include|"
    r"includes|including|implement|implements|cover(?:ed)?\s+(?:it\s+)?(?:with|by))\b(?:\s+" + _EN_MOD + r")*\s+tests?\b"
    r"|\b(?:a|an|one)\s+(?:new\s+)?(?:unit\s+|integration\s+|regression\s+|automated\s+|e2e\s+)?test\b(?!\s+(?:run|suite))"
    r"|\bnew\s+(?:unit\s+|integration\s+|regression\s+|automated\s+|e2e\s+)?tests?\b"
    r"|\btest\s+(?:file|case)s?\b\s+(?:for|that|covering)\b"
    r"|\btest_[a-z0-9_]{3,}\b(?!\.py)",
    re.I)
# Arabic: «أضف اختبارًا», «إضافة اختبار آلي», «الاختبار الجديد», «اختبارات جديدة», «اكتب اختبار», «ضيف اختبار»
_AR_VERB = r"(?:أضف|اضف|أضيف|اضيف|إضافة|اضافة|أضافة|ضيف|ضيّف|زيد|اكتب|أكتب|كتابة|أنشئ|انشئ|إنشاء|انشاء|غطِّ|غط)"
_AR_NEW_TEST = re.compile(
    _AR_VERB + r"\s+(?:\S+\s+){0,2}?[وب]?(?:ال)?اختبار"
    r"|(?:ال)?اختبار(?:ات|ًا|اً|ا)?\s+(?:\S+\s+)?(?:ال)?جديد"
    r"|اختبار(?:ًا|اً)",
    re.U)
_NEG_CLAUSE = re.compile(r"\b(unchanged|untouched|not\s+(?:be\s+)?(?:changed|modified|touched)|stays?\s+the\s+same)\b"
                         r"|بدون\s+تغيير|دون\s+تغيير|ما\s+(?:بيتغير|تتغير|يتغير)|بلا\s+تغيير", re.I | re.U)
_FILE = re.compile(r"(?<![\w/.-])((?:[\w.-]+/)*[\w-][\w.-]*\.(?:py|pyi|ts|tsx|js|jsx|mjs|cjs|go|rs|java|kt|rb|php|cs|"
                   r"swift|md|rst|json|ya?ml|toml|cfg|ini|sh|sql|html|css|scss|vue|svelte))(?![\w])", re.I)
_BACKTICK = re.compile(r"`([^`\n]{2,160})`")
_TEST_CMD = re.compile(r"\b(py\.?test|unittest|tox|nox|jest|vitest|mocha|rspec|phpunit|go\s+test|cargo\s+test|"
                       r"dotnet\s+test|mvn\s+(?:\S+\s+)*test|gradle\w*\s+test|(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?test|"
                       r"make\s+(?:test|check)|mix\s+test|swift\s+test|rake\s+(?:test|spec))\b", re.I)
_STATIC_CMD = re.compile(r"\b(ruff|mypy|pyright|flake8|black|eslint|tsc|prettier|pylint|golangci-lint|clippy|"
                         r"(?:npm|pnpm|yarn)\s+(?:run\s+)?(?:lint|typecheck|type-check))\b", re.I)
_BUILD_CMD = re.compile(r"\b((?:npm|pnpm|yarn|bun)\s+(?:run\s+)?build|go\s+build|cargo\s+build|dotnet\s+build|"
                        r"mvn\s+(?:\S+\s+)*(?:package|compile)|gradle\w*\s+build|make\b(?!\s+(?:test|check)))", re.I)
_TEST_PATH = re.compile(r"(?:^|/)(?:tests?|__tests__|spec|specs|testing)/|(?:^|/)test_[^/]+\.py$|_test\.(?:py|go)$|"
                        r"\.(?:test|spec)\.[cm]?[jt]sx?$|(?:^|/)[^/]*Tests?\.(?:cs|java|kt|swift)$|_spec\.rb$",
                        re.I)


def is_test_path(path: str) -> bool:
    return bool(_TEST_PATH.search(str(path or "").replace("\\", "/")))


def asks_for_new_test(text: str) -> bool:
    """PURE. The text asks for a NEW test (not «the existing tests keep passing»)."""
    t = str(text or "")
    return bool(_EN_NEW_TEST.search(t) or _AR_NEW_TEST.search(t))


def _clauses(text: str) -> list:
    return [c for c in re.split(r"[;\n،؛]|(?<=[.!?])\s", str(text or "")) if c.strip()]


def named_files(text: str) -> list:
    """PURE. File paths a Done-when names, minus those its clause says stay unchanged."""
    out = []
    for c in _clauses(text):
        if _NEG_CLAUSE.search(c):
            continue
        for m in _FILE.finditer(c):
            f = m.group(1).strip("./") if m.group(1).startswith("./") else m.group(1)
            if "://" in c[max(0, m.start() - 12):m.start()] or re.match(r"^\d+(\.\d+)+$", f):
                continue
            if f not in out:
                out.append(f)
    return out


def named_commands(text: str) -> list:
    """PURE. The test / lint / type-check / build commands a Done-when names: in backticks, or a test command in
    plain words («python -m pytest passes»). Other backticked text (a URL, a symbol, `python app.py`) is not a
    check Squad's gates run and is not treated as one."""
    t = str(text or "")
    out = []
    for m in _BACKTICK.finditer(t):
        c = m.group(1).strip()
        if (_TEST_CMD.search(c) or _STATIC_CMD.search(c) or _BUILD_CMD.search(c)) and c not in out:
            out.append(c)
    plain = _BACKTICK.sub(" ", t)
    for m in _TEST_CMD.finditer(plain):
        c = m.group(0).strip()
        if not any(c.lower() in o.lower() for o in out):
            out.append(c)
    return out


def needs_of(todo: dict) -> dict:
    """PURE. What one plan step must show in the change: {test, files, commands, done_when}."""
    d = todo.get("data") if isinstance(todo.get("data"), dict) else _json(todo.get("data"))
    title = str(d.get("title") or todo.get("title") or "")
    desc = str(todo.get("description") or "")
    done = " ".join(x for x in (str(d.get("done_when") or ""), str(todo.get("acceptance") or ""),
                                str(d.get("acceptance_check") or "")) if x.strip())
    kind = str(d.get("todo_type") or d.get("kind") or "").lower()
    test = kind in ("test", "tests", "test_update", "testing") or asks_for_new_test(title) or asks_for_new_test(done) \
        or asks_for_new_test(desc.split("\n", 1)[0])
    return {"test": bool(test), "files": named_files(done), "commands": named_commands(done), "done_when": done[:400],
            "title": (title or desc.split("\n", 1)[0])[:160]}


def _json(v: Any) -> dict:
    if isinstance(v, dict):
        return v
    try:
        x = json.loads(v) if isinstance(v, str) and v.strip() else {}
        return x if isinstance(x, dict) else {}
    except (ValueError, TypeError) as e:
        _log.debug("step_evidence.bad_todo_data", error=type(e).__name__)
        return {}


def _in_change(f: str, changed: list) -> bool:
    f = f.replace("\\", "/").lstrip("/")
    return any(c == f or c.endswith("/" + f) for c in changed)


def _command_ok(cmd: str, gates: dict) -> tuple:
    """(proven, why) for one named command, from the gates that ran."""
    tests = str(gates.get("tests") or "")
    static = str(gates.get("static") or "")
    if _TEST_CMD.search(cmd):
        if tests == "green":
            return True, ""
        if tests == "red":
            return False, f"`{cmd[:60]}` ran and failed"
        return False, f"`{cmd[:60]}` did not run in Squad's sandbox ({tests or 'no test suite found'})"
    if _STATIC_CMD.search(cmd):
        if static == "clean":
            return True, ""
        return False, f"`{cmd[:60]}` did not pass in Squad's static checks ({static or 'not run'})"
    return True, ""          # a build command: the ready gate runs only after a green build


def check(todos: list, changed: list, gates: Optional[dict] = None) -> dict:
    """PURE. → {steps: green|red|none, rows: [{step, title, status: done|missing, why}], missing: [...]}.
    todos = the plan's todo rows (with their final state); changed = file paths in the change vs the base;
    gates = {tests, static, test_command}."""
    g = gates or {}
    res: dict = {"steps": NONE, "rows": [], "missing": []}
    todos = [t for t in todos or [] if isinstance(t, dict)
             and str(t.get("state") or "") not in ("cancelled", "skipped_by_user")]
    if not todos:
        return res
    tests_added = [f for f in changed if is_test_path(f)]
    for i, t in enumerate(todos, 1):
        n = needs_of(t)
        why: list = []
        if n["test"] and not tests_added:
            why.append("asks for a new test, but no test file is in the change")
        miss_files = [f for f in n["files"] if not _in_change(f, changed)]
        if miss_files:
            why.append("names " + ", ".join(miss_files[:4]) + ", which the change does not touch")
        for c in n["commands"]:
            ok, w = _command_ok(c, g)
            if not ok:
                why.append(w)
        concrete = n["test"] or n["files"] or n["commands"]
        if str(t.get("state") or "") == "failed" and not (concrete and not why):
            why.insert(0, "the step ended without its change (not done)")
        row = {"step": i, "title": n["title"], "status": "missing" if why else "done",
               "why": "; ".join(why)[:300] if why else ("evidence in the change" if concrete else "")}
        res["rows"].append(row)
    res["missing"] = [r for r in res["rows"] if r["status"] == "missing"]
    res["steps"] = RED if res["missing"] else GREEN
    return res


def summary(r: Any) -> str:
    """PURE. One line for the verdict / PR body."""
    r = r if isinstance(r, dict) else {}
    rows = r.get("rows") or []
    done = sum(1 for x in rows if x.get("status") == "done")
    if r.get("steps") == GREEN:
        return f"Plan steps: {done}/{len(rows)} delivered (each «Done when» checked against the change)."
    if r.get("steps") == RED:
        miss = "; ".join(f"step {x['step']} «{str(x.get('title'))[:70]}»: {x.get('why')}" for x in r.get("missing") or [])
        return f"Plan steps: {done}/{len(rows)} delivered — NOT DONE: {miss[:700]}."
    return ""


def changed_files(cwd: str, base_sha: str) -> list:
    """The change vs the base: committed + working tree + new untracked files."""
    def git(*a: str) -> str:
        try:
            return subprocess.run(["git", *a], cwd=cwd, capture_output=True, text=True, timeout=60,
                                  check=False).stdout or ""
        except (OSError, subprocess.SubprocessError) as e:
            _log.debug("step_evidence.git_failed", error=type(e).__name__)
            return ""
    names = [n for n in git("diff", "--name-only", base_sha).splitlines() if n.strip()] if base_sha else []
    names += [n for n in git("ls-files", "--others", "--exclude-standard").splitlines() if n.strip()]
    return list(dict.fromkeys(names))


def _todos_with_state(spec_id: str, list_todos: Optional[Callable]) -> list:
    if list_todos is None:
        from v2.spec import list_todos_for_spec as list_todos  # noqa: PLC0415
    todos = list(list_todos(spec_id) or [])
    try:
        from v2.spec import list_milestones_for_todo, todo_state_from_milestones  # noqa: PLC0415
        for t in todos:
            if t.get("id") and str(t.get("state") or "") not in ("failed", "completed"):
                ms = list_milestones_for_todo(t["id"])
                if ms and todo_state_from_milestones(ms) == "failed":
                    t["state"] = "failed"
    except Exception as e:  # noqa: BLE001
        _log.debug("step_evidence.milestones_unavailable", error=type(e).__name__)
    return todos


def run(cwd: str, *, spec_id: str, base_sha: str, gates: Optional[dict] = None,
        list_todos: Optional[Callable] = None) -> dict:
    """The «plan steps» gate for one finalize build. → check()'s dict + {summary}. Never raises."""
    res: dict = {"steps": NONE, "rows": [], "missing": [], "summary": ""}
    if not enabled():
        res["steps"] = OFF
        return res
    if not spec_id:
        return res
    try:
        todos = _todos_with_state(spec_id, list_todos)
        res.update(check(todos, changed_files(cwd, base_sha), gates))
    except Exception as e:  # noqa: BLE001
        _log.warning("step_evidence.failed", error=f"{type(e).__name__}: {str(e)[:160]}")
        res.update(steps=NONE)
    res["summary"] = summary(res)
    _log.info("step_evidence.checked", spec_id=str(spec_id)[:16], status=res["steps"],
              missing=len(res.get("missing") or []))
    return res


__all__ = ["asks_for_new_test", "named_files", "named_commands", "needs_of", "is_test_path", "check", "summary",
           "changed_files", "run", "enabled"]
