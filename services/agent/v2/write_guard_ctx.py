"""v2/write_guard_ctx.py — the per-run context the executor's write-tool guards read.

Extracted from claude_runner.run_claude_code (docsfix 2026-11-09, so the frozen god-function
does not grow): infra-file authorization (the user task), the tests-only-on-request policy,
the exec-rails spec/todo meta, and the docs-create plan files / docs-step context.
Values and evaluation order are exactly the ones run_claude_code set inline before.
"""
from __future__ import annotations

from typing import Iterable, Optional


def for_run(task: str, pr_meta: Optional[dict], plan_machine: Optional[dict],
            expected_files: Iterable[str] | None) -> dict:
    from v2 import docs_create as _docs_create  # noqa: PLC0415
    from v2 import test_policy as _test_policy  # noqa: PLC0415
    pm = pr_meta or {}
    return {
        # The user task, so the write_file guard can decide whether infra-file edits are
        # authorized (feedback_infra_files_forbidden.md).
        "user_task": task or "",
        "tests_ok": _test_policy.requested_for_spec(pm.get("spec_id") or "", task),
        "tests_remove_only": _test_policy.removal_for_spec(pm.get("spec_id") or "", task),  # owner-requested removal
        # A+++ 2.4 exec_rails: spec/todo context for shadow rail events
        "rails_meta": {k: pm.get(k) or "" for k in ("spec_id", "todo_id")},
        # the plan's files (by reference) + lazy docs-step verdict for the new-.md rule.
        "docs_create": _docs_create.build_context(task=task or "", todo_id=pm.get("todo_id") or "",
                                                  plan_machine=plan_machine, expected_files=expected_files),
    }


__all__ = ["for_run"]
