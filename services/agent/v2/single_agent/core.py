"""One single-agent session over every repo of a request, with one repair round.

Environment-agnostic: production (on / shadow) and the offline replay both call
`execute()` with prepared checkouts. `build` is an optional async callable
(repo) -> (ok, error_text) — production passes Squad's preflight build.
"""
from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Optional

from observability.logging import get_logger

from . import cli, gates, prompt, todo_check

_log = get_logger("squadcode.single_agent")


@dataclass
class Repo:
    dir_name: str          # folder name under the session root
    path: str              # absolute checkout path (HEAD = base)
    project_id: str = ""
    project_name: str = ""
    repo_full: str = ""


@dataclass
class Outcome:
    ok: bool
    report: str = ""                      # the agent's final reply (summary or findings)
    cost_usd: float = 0.0
    turns: int = 0
    secs: float = 0.0
    session_id: str = ""
    repaired: bool = False
    failures_first: list = field(default_factory=list)
    failures_final: list = field(default_factory=list)
    hard_rule_actions: list = field(default_factory=list)
    diffs: dict = field(default_factory=dict)    # dir_name -> (name_status, diff)
    error: str = ""
    todo_status: list = field(default_factory=list)   # todo_check.verify rows (approved todos only)
    tests: dict = field(default_factory=dict)         # sa-fixes2: tests_run.summary per repo (final run)
    tests_first: dict = field(default_factory=dict)   # the run after the first turn (before the repair round)

    def changed(self) -> list:
        return [d for d, (ns, _) in self.diffs.items() if (ns or "").strip()]


async def _check(repos: list, build: Optional[Callable], *, tests_asked: bool,
                 report_only: bool, tests=None) -> tuple:
    diffs, fails = {}, []
    for r in repos:
        ns, diff = gates.snapshot(r.path)
        diffs[r.dir_name] = (ns, diff)
        fails += gates.failures(r.dir_name, ns, diff, tests_asked=tests_asked, report_only=report_only)
    if build and not report_only:
        async def one(r):
            try:
                return r, await build(r)
            except Exception as e:  # noqa: BLE001 — a crashed build is not the agent's fault
                _log.warning("single_agent.build_crashed", repo=r.dir_name, error=str(e)[:200])
                return r, (True, "")
        # every changed repo builds at the same time (prep-time fix 2026-12-13: v1 + v2 ran one after the other)
        for r, (ok, err) in await asyncio.gather(*(one(r) for r in repos if (diffs[r.dir_name][0] or "").strip())):
            if not ok:
                fails.append(f"{r.dir_name}: the build FAILED. Build output (errors first):\n"
                             + (err or "")[-3500:])
    tres: dict = {}
    if tests is not None and not report_only:     # sa-fixes2 Squad runs the relevant tests itself
        from . import tests_run  # noqa: PLC0415
        tres = await tests.results(diffs)
        fails += tests_run.failures(tres)
    return diffs, fails, tres


async def execute(repos: list, *, request: str, criteria: list, tenant: str, root: str,
                  creds: dict, size: str = "M", lessons_block: str = "", others: list | None = None,
                  build: Optional[Callable[[Repo], Awaitable[tuple]]] = None,
                  tests_asked: bool = False, report_only: bool = False, todos: list | None = None,
                  tests=None, context: str = "", evidence: bool = False) -> Outcome:
    """Run the session in `root` (the parent of every repo dir), gate, repair once. todos = the approved
    todo rows: they go into the prompt, every one is checked against the diff (todo_check) and a not-done one
    joins the same single repair round. tests = a tests_run.Session: provisioned while the agent
    works, run after each turn, failures join the same repair round. context = the follow-up / evidence block
; evidence = the evidence-before-cause + needs_access rules."""
    items = todo_check.items(todos) if todos and not report_only else []
    tests = tests if (tests is not None and not report_only) else None
    system = prompt.system_prompt(
        tenant=tenant, repos=[(r.dir_name, r.project_name, r.repo_full) for r in repos],
        others=others, lessons_block=lessons_block, report_only=report_only, tests=tests is not None,
        evidence=evidence)
    cfg = os.path.join(root, ".sq-agent")
    extra = "\n\n".join(x for x in ((context or "").strip(), tests.prompt_block() if tests is not None else "") if x)
    if tests is not None:
        tests.start()
    first = await cli.run(root, prompt.task_prompt(request, criteria, report_only, todos=items, extra=extra,
                                                   needs_access=evidence), system=system,
                          size=size, creds=creds, config_dir=cfg, read_only=report_only)
    out = Outcome(ok=first.ok, report=first.text, cost_usd=first.cost_usd, turns=first.turns,
                  secs=first.secs, session_id=first.session_id, error=first.error)
    if not first.session_id:
        return out
    diffs, fails, tres = await _check(repos, build, tests_asked=tests_asked, report_only=report_only, tests=tests)
    out.diffs, out.failures_first, out.tests_first = diffs, fails, tres
    claims, _ = todo_check.parse(first.text)
    missing = todo_check.missing(todo_check.verify(items, claims, diffs, repos)) if items else []
    if (fails or missing) and not report_only:
        fix = await cli.run(root, prompt.repair_prompt(fails, missing), system=system, size=size,
                            creds=creds, config_dir=cfg, resume=first.session_id,
                            budget=max(1.0, cli.BUDGET_USD.get(size, 4.0) / 2))
        out.repaired = True
        out.cost_usd += fix.cost_usd
        out.turns += fix.turns
        out.secs += fix.secs
        out.report = fix.text or out.report
        out.ok = out.ok and fix.ok
        diffs, fails, tres = await _check(repos, build, tests_asked=tests_asked, report_only=False, tests=tests)
        out.diffs, out.failures_final = diffs, fails
        claims.update(todo_check.parse(fix.text)[0])
    else:
        out.failures_final = fails
    if tests is not None:
        from . import tests_run  # noqa: PLC0415
        out.tests = tests_run.summary(tres, tests.stacks)
    if report_only:
        for r in repos:
            gates.revert_all(r.path)
    else:
        for r in repos:
            out.hard_rule_actions += gates.enforce_hard_rules(
                r.path, out.diffs.get(r.dir_name, ("", ""))[0], tests_asked=tests_asked)
        if out.hard_rule_actions:
            out.diffs = {r.dir_name: gates.snapshot(r.path) for r in repos}
        out.todo_status = todo_check.verify(items, claims, out.diffs, repos) if items else []
        if out.tests:
            todo_check.attach_tests(out.todo_status, out.tests)
        out.report = todo_check.parse(out.report)[1]
    _log.info("single_agent.execute_done", ok=out.ok, repos=len(repos), changed=len(out.changed()),
              repaired=out.repaired, first_failures=len(out.failures_first),
              final_failures=len(out.failures_final), cost_usd=round(out.cost_usd, 4),
              todos=len(items), todos_not_done=len(todo_check.missing(out.todo_status)),
              todos_manual=len(todo_check.manual(out.todo_status)), report_only=report_only,
              tests=",".join(f"{d[:12]}={(r or {}).get('status')}" for d, r in (out.tests or {}).items())[:200])
    return out
