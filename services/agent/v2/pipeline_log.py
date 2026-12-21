"""
v2/pipeline_log.py — Structured pipeline logging for local debugging.

All output is gated by SQ_VERBOSE_LLM=true. Every stage emits clear
section headers so you can follow a task from receipt to completion.

Output format:
  ┌─ [STAGE] Title ──────────────────────────────
  │  key: value
  │  key: value
  └─ [STAGE] done / failed ─────────────────────

One call per event. Never raises. Thread-safe (only uses print+flush).
"""
from __future__ import annotations

import os
import time
from typing import Any


def _on() -> bool:
    return (os.getenv("SQ_VERBOSE_LLM", "") or "").strip().lower() == "true"


def _ts() -> str:
    return time.strftime("%H:%M:%S")


def _line(char: str = "─", width: int = 70) -> str:
    return char * width


def _p(*parts: str) -> None:
    print("\n".join(parts), flush=True)


# ─── Public API ────────────────────────────────────────────────────────────────

def task_received(*, phone: str, text: str, channel: str) -> None:
    if not _on():
        return
    _p(
        "",
        f"╔{'═' * 68}╗",
        f"║  [{_ts()}] TASK RECEIVED                                          ║",
        f"╚{'═' * 68}╝",
        f"  channel : {channel}",
        f"  phone   : ...{phone[-6:] if phone else '?'}",
        f"  message : {text[:200]}{'...' if len(text) > 200 else ''}",
        "",
    )


def stage_start(stage: str, *, detail: str = "", **kw: Any) -> None:
    if not _on():
        return
    pairs = "  ".join(f"{k}={v}" for k, v in kw.items() if v not in (None, "", [], {}))
    _p(
        "",
        f"┌─ [{_ts()}] ▶ STAGE: {stage} {'─' * max(0, 55 - len(stage))}",
        *([ f"│  {detail}"] if detail else []),
        *([ f"│  {pairs}"] if pairs else []),
    )


def stage_done(stage: str, *, detail: str = "", **kw: Any) -> None:
    if not _on():
        return
    pairs = "  ".join(f"{k}={v}" for k, v in kw.items() if v not in (None, "", [], {}))
    _p(
        *([ f"│  ✅ {detail}"] if detail else []),
        *([ f"│  {pairs}"] if pairs else []),
        f"└─ [{_ts()}] ✅ DONE: {stage} {'─' * max(0, 56 - len(stage))}",
        "",
    )


def stage_failed(stage: str, *, error: str = "", **kw: Any) -> None:
    if not _on():
        return
    pairs = "  ".join(f"{k}={v}" for k, v in kw.items() if v not in (None, "", [], {}))
    _p(
        *([ f"│  ❌ error: {error[:300]}"] if error else []),
        *([ f"│  {pairs}"] if pairs else []),
        f"└─ [{_ts()}] ❌ FAILED: {stage} {'─' * max(0, 54 - len(stage))}",
        "",
    )


def llm_call(*, task_type: str, model: str, system_chars: int, user_chars: int, system_preview: str = "", user_preview: str = "") -> None:
    if not _on():
        return
    _p(
        f"│  🤖 LLM CALL  task={task_type}  model={model}",
        f"│     system  : {system_chars} chars — {system_preview[:120]}{'...' if system_chars > 120 else ''}",
        f"│     user    : {user_chars} chars — {user_preview[:120]}{'...' if user_chars > 120 else ''}",
    )


def llm_response(*, task_type: str, ok: bool, raw_chars: int, latency_ms: int, in_tokens: int = 0, out_tokens: int = 0, error: str = "", preview: str = "") -> None:
    if not _on():
        return
    status = "✅" if ok else "❌"
    _p(
        f"│  {status} LLM RESPONSE  task={task_type}  ok={ok}  {latency_ms}ms  in={in_tokens}  out={out_tokens}",
        *([ f"│     error   : {error[:200]}"] if error else []),
        *([ f"│     preview : {preview[:300]}{'...' if raw_chars > 300 else ''}"] if preview else []),
    )


def spec_result(*, spec_id: str, intent: str, scope: str, todo_count: int, todos: list[dict]) -> None:
    if not _on():
        return
    lines = [
        "│  📋 SPEC GENERATED",
        f"│     spec_id    : {spec_id}",
        f"│     scope      : {scope}",
        f"│     intent     : {intent[:200]}{'...' if len(intent) > 200 else ''}",
        f"│     todos ({todo_count}) :",
    ]
    for i, t in enumerate(todos, 1):
        desc = (t.get("description") or t.get("text") or "")[:100]
        projects = ", ".join(t.get("project_ids") or [])
        lines.append(f"│       [{i}] {desc}  → [{projects}]")
    _p(*lines)


def todo_progress(*, todo_id: str, index: int, total: int, stage: str, project: str, description: str = "") -> None:
    if not _on():
        return
    _p(
        f"│  📌 TODO [{index}/{total}]  id={todo_id[:12]}  stage={stage}  project={project}",
        *([ f"│           {description[:120]}"] if description else []),
    )


def milestone_progress(*, milestone_id: str, todo_desc: str, project: str, stage: str, status: str = "") -> None:
    if not _on():
        return
    _p(
        f"│  🏁 MILESTONE  id={milestone_id[:12]}  project={project}  stage={stage}  status={status}",
        f"│              todo: {todo_desc[:100]}",
    )


def tool_call(*, round_n: int, name: str, args_preview: str) -> None:
    if not _on():
        return
    _p(f"│    🔧 round {round_n}  tool={name}  args={args_preview[:150]}")


def tool_result(*, name: str, chars: int, preview: str) -> None:
    if not _on():
        return
    _p(f"│    ↩  result({chars} chars): {preview[:200]}{'...' if chars > 200 else ''}")


def analysis_result(*, todo_id: str, ok: bool, rounds: int, model: str, summary: str = "", error: str = "") -> None:
    if not _on():
        return
    status = "✅" if ok else "❌"
    _p(
        f"│  {status} ANALYSIS  todo={todo_id[:12]}  ok={ok}  rounds={rounds}  model={model}",
        *([ f"│     summary  : {summary[:200]}"] if summary else []),
        *([ f"│     error    : {error[:200]}"] if error else []),
    )


def plan_result(*, milestone_id: str, ok: bool, no_diff: bool, blocked: bool, ask_user: bool, plan_chars: int, error: str = "") -> None:
    if not _on():
        return
    status = "✅" if ok and not blocked else ("⚠️" if ask_user else "❌")
    flags = []
    if no_diff:
        flags.append("NO_CHANGES_NEEDED")
    if blocked:
        flags.append("BLOCKED")
    if ask_user:
        flags.append("ASK_USER")
    _p(
        f"│  {status} PLAN  milestone={milestone_id[:12]}  ok={ok}  plan_chars={plan_chars}",
        *([ f"│     flags    : {', '.join(flags)}"] if flags else []),
        *([ f"│     error    : {error[:200]}"] if error else []),
    )


def execution_result(*, milestone_id: str, status: str, branch: str, files_changed: int, pr_url: str = "", error: str = "") -> None:
    if not _on():
        return
    icon = "✅" if status == "SUCCESS" else ("⚠️" if status == "PARTIAL" else "❌")
    _p(
        f"│  {icon} EXECUTION  milestone={milestone_id[:12]}  status={status}",
        f"│     branch       : {branch}",
        f"│     files_changed: {files_changed}",
        *([ f"│     pr_url      : {pr_url}"] if pr_url else []),
        *([ f"│     error       : {error[:200]}"] if error else []),
    )


def pipeline_summary(*, spec_id: str, todos_ok: int, todos_fail: int, milestones_ok: int, milestones_fail: int, pr_urls: list[str]) -> None:
    if not _on():
        return
    _p(
        "",
        f"╔{'═' * 68}╗",
        f"║  [{_ts()}] PIPELINE COMPLETE                                      ║",
        f"╚{'═' * 68}╝",
        f"  spec       : {spec_id}",
        f"  todos      : {todos_ok} ok / {todos_fail} failed",
        f"  milestones : {milestones_ok} ok / {milestones_fail} failed",
        *(["  PRs        :"] + [f"    {u}" for u in pr_urls] if pr_urls else ["  PRs        : none"]),
        "",
    )
