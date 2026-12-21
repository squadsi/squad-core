"""Hotfix 2026-10-26: initiative.plan died for a NEW build (ini_53834d68a0,
near-empty target repos + context repos) with
  TypeError: can only concatenate str (not "bool") to str
The worker runs structlog's default chain (ConsoleRenderer), which treats a
`stack` / `exception` event key as a traceback string ("\n" + value). The
greenfield log line passed stack=bool(...) → every plan draft of a new build
crashed before the LLM call.
"""
from __future__ import annotations

import ast
import asyncio
import io
from pathlib import Path

import structlog

from initiatives import approvals, code_map, gates, memory, notify, plan_store, store
from initiatives import greenfield as gf
from initiatives import kickoff_context as kc
from initiatives import plan as pl

AGENT = Path(__file__).resolve().parents[1]
_LEVELS = {"debug", "info", "warning", "warn", "error", "exception", "critical", "msg"}
_RESERVED = {"stack", "exception"}


def _console_logger():
    buf = io.StringIO()
    lg = structlog.wrap_logger(structlog.PrintLogger(file=buf), processors=[
        structlog.processors.add_log_level,
        structlog.dev.ConsoleRenderer(colors=False)])
    return lg, buf


def _plan():
    return {"features": [{"title": "Foundation", "milestones": [
        {"title": "Scaffold + design system", "outcome": "the empty app runs",
         "acceptance": ["app boots"], "spec_estimate": 3, "repos": ["funnelsfront"]},
        {"title": "Funnel builder", "outcome": "a coach builds a funnel",
         "acceptance": ["funnel saved"], "spec_estimate": 6, "repos": ["FunnelsBack"]}]}],
        "assumptions": [{"text": "Stack: Next.js + NestJS", "impacts": 1}]}


def _new_build_env(monkeypatch, sent):
    """ini_53834d68a0's shape: kind=new, planning, two near-empty TARGET repos
    (so no repo wait), two CONTEXT repos (clash check + design facts)."""
    from initiatives import question_queue
    monkeypatch.setattr(question_queue, "open_rows", lambda t, i: [])
    ini = {"id": "ini_x", "tenant_id": "t", "name": "The funnels in acme", "kind": "new",
           "status": "planning", "goal": "Sales funnels for Acme courses",
           "charter_json": {"versions": [{"goal": "Funnels", "scope_in": [
               {"text": "Funnel pages for courses"}, "Checkout steps"],
               "constraints": ["Stack: Next.js + NestJS"]}],
               "kickoff": {"slots": {"stack": True}}}}
    targets = [{"project_id": "p_fb", "repo_name": "FunnelsBack", "role": "target"},
               {"project_id": "p_ff", "repo_name": "funnelsfront", "role": "target"}]
    ctx = [{"project_id": "p_main", "repo_name": "Acme Main App", "role": "context"},
           {"project_id": "p_ai", "repo_name": "Acme AI Project", "role": "context"}]
    monkeypatch.setattr(gates.flag, "is_active", lambda *a, **k: True)
    monkeypatch.setattr(gf, "enabled", lambda *a, **k: True)
    monkeypatch.setattr(store, "get", lambda *a, **k: dict(ini))
    monkeypatch.setattr(store, "initiative_repos", lambda *a, **k: list(targets))
    monkeypatch.setattr(store, "context_repos", lambda *a, **k: list(ctx))
    monkeypatch.setattr(store, "tenant_repos", lambda *a, **k: [
        {"project_id": r["project_id"], "name": r["repo_name"]} for r in targets + ctx])
    monkeypatch.setattr(gf, "_context_nodes", lambda *a, **k: [
        {"kind": "db_table", "name": "funnels", "repo": "Acme Main App"}])
    monkeypatch.setattr(kc, "code_facts", lambda *a, **k: [
        "Acme Main App: design-system / theme files: src/styles/tokens.scss."])
    monkeypatch.setattr(code_map, "code_list", lambda *a, **k: [])
    monkeypatch.setattr(memory, "select", lambda *a, **k: {"block": "", "ids": [], "tokens": 0})
    monkeypatch.setattr(pl, "llm_json", lambda *a, **k: _plan())
    monkeypatch.setattr(plan_store, "propose_plan", lambda **k: 77)
    monkeypatch.setattr(gates, "_a_user", lambda *a, **k: ({"A": "u_alex"}, {"id": "u_alex"}))

    async def _req(**k):
        sent.append(k)
    monkeypatch.setattr(approvals, "request_decision", _req)

    async def _send(*a, **k):
        sent.append({"failed": a})
    monkeypatch.setattr(notify, "send", _send)


def test_new_build_plan_draft_survives_console_renderer(monkeypatch):
    lg, buf = _console_logger()
    monkeypatch.setattr(gates, "log", lg)
    sent: list = []
    _new_build_env(monkeypatch, sent)
    out = asyncio.run(gates.draft_plan("t", "ini_x"))
    assert out["ok"] is True and out["decision_id"] == 77
    assert len(sent) == 1 and sent[0]["kind"] == "plan_approval"
    assert "funnels" in out["text_en"]                    # context clash is shown
    assert "project_plan_greenfield" in buf.getvalue()
    assert "has_stack=True" in buf.getvalue()


def test_stack_hint_ignores_a_non_text_slot():
    assert gf.stack_hint({"constraints": ["Stack: Next.js"]}, {"slots": {"stack": True}}) == "Next.js"
    assert gf.stack_hint({}, {"slots": {"stack": True}}) == ""


def test_the_old_log_line_really_crashed_the_console_renderer():
    lg, _ = _console_logger()
    try:
        lg.info("x", stack=True)
    except TypeError as e:
        assert "bool" in str(e)
    else:  # structlog changed: keep the ratchet below anyway
        pass


def _log_calls_with_reserved_keys(path: Path) -> list[str]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (SyntaxError, UnicodeDecodeError):
        return []
    bad = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr in _LEVELS):
            continue
        recv = node.func.value
        name = getattr(recv, "id", None) or getattr(recv, "attr", None) or ""
        if "log" not in name.lower():
            continue
        for kw in node.keywords:
            if kw.arg in _RESERVED:
                bad.append(f"{path.relative_to(AGENT)}:{node.lineno} {kw.arg}=")
    return bad


def test_no_structlog_call_passes_stack_or_exception_keys():
    """Ratchet: structlog's ConsoleRenderer pops `stack` / `exception` and
    concatenates them to a str — a non-str value crashes the caller (worker)."""
    bad = []
    for p in AGENT.rglob("*.py"):
        if "tests" in p.parts or ".venv" in p.parts or "site-packages" in p.parts:
            continue
        bad += _log_calls_with_reserved_keys(p)
    assert not bad, bad
