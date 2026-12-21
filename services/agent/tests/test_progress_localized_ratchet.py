"""Ratchet: a customer-facing line in
the spec pipeline / project-step modules is BUILT in the reader's language
(v2/progress_i18n.py, i18n.strings, or another bilingual builder) — never a
raw English literal handed to a send call.

Incident: an Arabic project thread (epic 31 / step 120) got «✅ Spec approved.
Working through 3 todos…», «🔧 Running … todo 1/3: …», «❓ … planner needs
clarification: …» — English f-strings passed straight to wa_send; project
steps run in 'epic:' sessions whose messages skip the outbound translate.

Rule (AST): a send call (_safe_send / _safe_wa_send / wa_send / safe_send /
_send_text) whose message argument is a string literal / f-string with
English words is a RAW TEMPLATE. Existing ones are frozen per module below;
the count may only go DOWN (bank it here when it does) — a new one fails.
Also: the three templates of the incident may not appear as a literal in any
of these modules again (they live in v2/progress_i18n.py only).
"""
from __future__ import annotations

import ast
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parent.parent
MODULES = (
    "v2/orchestration/spec_pipeline.py",
    "v2/orchestration/spec_pipeline_v2.py",
    "v2/orchestration/spec_orchestrator.py",
    "v2/orchestration/planner_park.py",
    "v2/orchestration/todo_announce.py",
    "v2/todo_messages.py",
)
SEND = {"_safe_send", "_safe_wa_send", "wa_send", "safe_send", "_send_text"}
# raw English templates still sent somewhere in these modules (frozen 2026-11-03).
BASELINE = {
    "v2/orchestration/spec_pipeline.py": 41,
    "v2/orchestration/spec_pipeline_v2.py": 7,
    "v2/orchestration/spec_orchestrator.py": 1,
}
FORBIDDEN = ("Spec approved. Working through", "planner needs clarification:",
             "Spec approved. Analyzing", "re-planning *")
_WORD = re.compile(r"[A-Za-z]{3,}")
_ARABIC = re.compile("[\u0600-\u06FF]")   # a literal with both copies is bilingual-built


def _name(fn: ast.AST) -> str:
    if isinstance(fn, ast.Name):
        return fn.id
    if isinstance(fn, ast.Attribute):
        return fn.attr
    return ""


def _literal_text(node: ast.AST) -> str | None:
    """The static text of a str literal / f-string / concatenation, else None."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value for v in node.values
                       if isinstance(v, ast.Constant) and isinstance(v.value, str))
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        a, b = _literal_text(node.left), _literal_text(node.right)
        if a is None and b is None:
            return None
        return (a or "") + (b or "")
    return None


def raw_templates(path: str, root: pathlib.Path = ROOT) -> list[tuple[int, str]]:
    src = (root / path).read_text(encoding="utf-8")
    out = []
    for node in ast.walk(ast.parse(src)):
        if not isinstance(node, ast.Call) or _name(node.func) not in SEND:
            continue
        args = list(node.args) + [k.value for k in node.keywords if k.arg in ("text", "message")]
        for a in args:
            t = _literal_text(a)
            if t and _WORD.search(t) and not _ARABIC.search(t):
                out.append((node.lineno, t[:70]))
                break
    return out


def _customer_literals(path: str):
    """Every str literal of the module except docstrings and print()/log args."""
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    skip: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = getattr(node, "body", [])
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                skip.add(id(body[0].value))
        if isinstance(node, ast.Call) and (
                _name(node.func) in ("print", "debug", "info", "warning", "error", "exception")):
            for sub in ast.walk(node):
                skip.add(id(sub))
    for node in ast.walk(tree):
        if id(node) in skip:
            continue
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.lineno, node.value


def test_no_new_raw_english_templates_at_send_sites():
    problems = []
    for m in MODULES:
        found = raw_templates(m)
        frozen = BASELINE.get(m, 0)
        if len(found) > frozen:
            problems.append(f"{m}: {len(found)} raw English send templates (frozen {frozen}): "
                            + "; ".join(f"L{ln} {t!r}" for ln, t in found))
        elif len(found) < frozen:
            problems.append(f"{m}: {len(found)} < frozen {frozen} — bank the win: lower BASELINE")
    assert not problems, (
        "PROGRESS-LOCALIZED RATCHET:\n  " + "\n  ".join(problems)
        + "\n  → build the line with v2/progress_i18n.py (or i18n.strings) in the reader's language.")


def test_incident_templates_live_only_in_the_builder():
    hits = []
    for m in MODULES:
        for ln, s in _customer_literals(m):
            if any(f in s for f in FORBIDDEN):
                hits.append(f"{m}:{ln} {s[:60]!r}")
    assert not hits, "English incident templates outside v2/progress_i18n.py:\n  " + "\n  ".join(hits)
    built = (ROOT / "v2/progress_i18n.py").read_text(encoding="utf-8")
    assert all(f.split(".")[0] in built for f in FORBIDDEN)


def test_scanner_sees_a_raw_template(tmp_path):
    """The detector itself works (a ratchet that sees nothing proves nothing)."""
    (tmp_path / "m.py").write_text(
        "async def f(wa_send, phone, n):\n"
        "    await _safe_send(wa_send, phone, f'🔧 Running todo {n}', 'x', 'y')\n"
        "    await _safe_send(wa_send, phone, _progress.say(None, 'running'), 'x', 'y')\n"
        "    await _safe_send(wa_send, phone, 'ℹ️ Done\\nℹ️ خلص', 'x', 'y')\n", encoding="utf-8")
    assert [ln for ln, _t in raw_templates("m.py", tmp_path)] == [2]
