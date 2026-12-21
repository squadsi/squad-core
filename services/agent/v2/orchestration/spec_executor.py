"""
v2/orchestration/spec_executor.py — spec-owned execution loop.

Replaces the V2 sprint executor for spec-flow sessions. The critical
difference from V2's _execute_sprint:

  V2 path (the one that deadlocked 2026-04-19):
    spec → bridge creates feature + 7 user_stories + sprint row →
    _execute_sprint polls child sessions → reads PR URLs back via the
    LEGACY task_spec module → rolls up sprint.state → rolls up session
    state (separately) → if any of those rollups lag or diverge, the
    session state machine silently ignores new user input.

  Spec path (this module):
    spec → for each approved todo: for each project in todo.project_ids:
    create a milestone row (parented under todo via the todo_id FK from
    migration 026+027). Spawn child session with data.spec_milestone_id
    so the child's own session-state transitions automatically sync
    the milestone status via session_manager.update's post-hook.

The only state machines that matter are spec.state + todo.state +
milestone.status. session.state becomes "conversation handle only" —
we still use it to know when to accept new user input, but it never
drives roll-up logic. No sprint_orchestrator, no feature, no user_story.

What's NOT in Phase B.1:
  - Rewrite of the per-project execution itself (still uses V1's
    _create_spec_and_analyze pipeline inside the child session).
    Phase B.2 replaces that with a direct function call that consumes
    the spec's already-computed per_project_analysis.
  - Auto-resume on restart — recovery_agent.recover_stuck_specs just
    marks stuck specs as failed + surfaces in admin for now.
"""
from __future__ import annotations

import asyncio
from typing import Optional

from . import session_manager


async def execute_spec(
    spec_id: str,
    session_id: str,
    tenant_id: str,
    workspace_id: str,
    phone: str,
    channel: str,
    chat_id: str,
    wa_send_func,
) -> None:
    """Drive a spec's todos to terminal state.

    Contract: this function runs on a background task (_safe_background
    wrapped). It's NOT allowed to raise — any exception is caught,
    spec marked failed, final summary sent to user.
    """
    from v2.pipeline_log import execution_result as _ex_res
    from v2.pipeline_log import milestone_progress as _ex_ms
    from v2.pipeline_log import pipeline_summary as _ex_summary
    from v2.pipeline_log import stage_done as _ex_done
    from v2.pipeline_log import stage_failed as _ex_sfail
    from v2.pipeline_log import stage_start as _ex_start
    from v2.pipeline_log import todo_progress as _ex_todo
    from v2.spec import (
        create_milestone_for_todo,
        get_spec,
        list_milestones_for_todo,
        list_todos_for_spec,
        roll_up_spec_state,
        roll_up_todo_state,
        update_milestone_status,
        update_spec,
        update_todo,
    )

    try:
        spec = get_spec(spec_id)
        if not spec:
            print(f"[spec_executor] spec {spec_id} vanished pre-execution", flush=True)
            return

        # Resolve project metadata once — needed for milestone `title`
        # + for child session context.
        projects = _load_projects(phone, tenant_id)

        todos = list_todos_for_spec(spec_id)
        todos_in_order = [
            t for t in sorted(todos, key=lambda x: x.get("order_idx", 0))
            if (t.get("state") or "pending") not in ("cancelled", "skipped")
        ]

        _ex_start("EXECUTION", spec_id=spec_id[:12], todos=len(todos_in_order))

        for todo in todos_in_order:
            if not _is_session_active(session_id):
                print(
                    f"[spec_executor] session {session_id[:8]} no longer active — stopping",
                    flush=True,
                )
                update_spec(spec_id, state="cancelled")
                return

            todo_id = todo["id"]
            update_todo(todo_id, state="executing")
            _ex_todo(
                todo_id=todo_id,
                index=todos_in_order.index(todo) + 1,
                total=len(todos_in_order),
                stage="executing",
                project=", ".join(todo.get("project_ids") or []),
                description=todo.get("description", "")[:80],
            )

            # Resolve this todo's project set.
            pids = todo.get("project_ids") or []
            if isinstance(pids, str):
                import json as _j
                try:
                    pids = _j.loads(pids)
                except Exception:
                    pids = []
            pids = [p for p in pids if isinstance(p, str) and p]
            if not pids:
                update_todo(todo_id, state="skipped",
                            data={"skip_reason": "no project_ids"})
                continue

            # One milestone per (todo, project). The child session that
            # drives each milestone carries data.spec_milestone_id so
            # its state transitions auto-update the milestone.
            for pid in pids:
                if pid not in projects:
                    print(
                        f"[spec_executor] project {pid} not in user's "
                        f"workspace — skipping for todo {todo_id[:12]}",
                        flush=True,
                    )
                    continue

                project_name = (projects.get(pid) or {}).get("name", pid)
                milestone = create_milestone_for_todo(
                    todo_id=todo_id,
                    project_id=pid,
                    owner_id=phone,
                    tenant_id=tenant_id,
                    workspace_id=workspace_id,
                    session_id=session_id,
                    title=(todo.get("description") or "")[:256],
                    original_text=todo.get("description", ""),
                    language="en",
                    status="intake",
                )
                if not milestone:
                    print(
                        f"[spec_executor] failed to create milestone "
                        f"for todo={todo_id[:12]} project={pid}",
                        flush=True,
                    )
                    continue

                await wa_send_func(
                    phone,
                    f"🔧 Starting: *{todo.get('description', '')[:80]}* "
                    f"on _{project_name}_...",
                    channel, chat_id,
                )

                child_state = await _run_milestone(
                    milestone=milestone,
                    todo=todo,
                    parent_session_id=session_id,
                    tenant_id=tenant_id,
                    workspace_id=workspace_id,
                    phone=phone,
                    channel=channel,
                    chat_id=chat_id,
                )

                # Roll back from session state → milestone status.
                # (Normally the session_manager.update hook handles this
                # on each transition, but the terminal write might race
                # the final read — write explicitly here.)
                terminal_map = {
                    "completed": "complete",
                    "failed": "failed",
                    "cancelled": "cancelled",
                    "expired": "failed",
                }
                final_ms_status = terminal_map.get(child_state, "failed")
                update_milestone_status(milestone["id"], final_ms_status,
                                        error=f"child session state={child_state}" if final_ms_status == "failed" else "")

            # After all milestones for this todo finish, roll up.
            new_todo_state = roll_up_todo_state(todo_id)
            update_todo(todo_id, state=new_todo_state)

        # All todos walked — finalise spec state and send summary.
        final_state = roll_up_spec_state(spec_id)
        update_spec(spec_id, state=final_state)
        await _send_final_summary(
            spec_id, session_id, phone, channel, chat_id, wa_send_func,
        )

    except Exception as e:
        print(
            f"[spec_executor] UNCAUGHT: spec={spec_id[:12]} "
            f"session={session_id[:8]} err={type(e).__name__}: {str(e)[:300]}",
            flush=True,
        )
        try:
            from v2.spec import update_spec
            update_spec(spec_id, state="failed")
            session_manager.update(session_id, state="failed")
        except Exception:
            pass
        try:
            await wa_send_func(
                phone,
                f"❌ Execution failed: {type(e).__name__}. Ask me to retry.",
                channel, chat_id,
            )
        except Exception:
            pass


# ─────────────────────────────────────────────────────────────────────
# Per-milestone: spawn child session, wait for terminal state
# ─────────────────────────────────────────────────────────────────────


async def _run_milestone(
    milestone: dict,
    todo: dict,
    parent_session_id: str,
    tenant_id: str,
    workspace_id: str,
    phone: str,
    channel: str,
    chat_id: str,
) -> str:
    """Spawn a child session for a single (todo, project) pair, wait
    for it to reach a terminal state, return that state.

    The child carries `data.spec_milestone_id` so session_manager's
    post-update hook can sync milestone status on every transition
    without the executor having to poll it.
    """
    from v2.pipeline_log import milestone_progress as _ml_prog
    from v2.pipeline_log import stage_done as _ml_done
    from v2.pipeline_log import stage_failed as _ml_fail
    _ml_prog(
        milestone_id=milestone["id"],
        todo_desc=todo.get("description", "")[:80],
        project=milestone.get("project_id", ""),
        stage="spawning_child_session",
    )

    child = session_manager.create_session(
        phone=phone, tenant_id=tenant_id, workspace_id=workspace_id,
        channel=channel, chat_id=chat_id,
    )
    session_manager.update(
        child["id"],
        parent_session_id=parent_session_id,
        data={
            "spec_milestone_id": milestone["id"],
            "spec_todo_id": todo["id"],
            "spec_id": milestone.get("session_id", "") and _spec_id_for_session(parent_session_id),
            "pinned_project_id": milestone["project_id"],
            "owner_phone": phone,
            # Explicit marker: this child is the spec executor's work
            # unit, not a fresh user task. V1's escalation/classifier
            # path checks this to avoid re-planning already-planned
            # work into nested feature-sprints.
            "spec_child": True,
        },
    )
    # Inject the todo description as the child's "user message" so
    # V1's _handle_new_message treats it like a fresh task for that
    # specific project.
    session_manager.add_message(
        child["id"], "user", todo.get("description", "") or "Execute todo",
    )

    # Dispatch through V1's direct spec-child entry. This bypasses
    # V1.handle_message — no phone-based session lookup (which would
    # find the spec parent and auto-cancel it), no brain classifier,
    # no feature escalation, no spec_dual_write duplicate-persist.
    # The child's project is PRE-KNOWN (from the todo's project_ids);
    # run_spec_child_milestone builds the classification directly and
    # jumps to _run_analysis_background.
    # P0.3: the V1 orchestrator that owned run_spec_child_milestone was
    # deleted (#72). This module has NO live callers — fail loudly if
    # anything ever revives it instead of dying on a lazy ImportError.
    raise RuntimeError(
        "spec_executor V1 child dispatch was removed in P0.3 — "
        "the live path is spec_pipeline; do not revive this module")

    terminal = await _wait_for_terminal(child["id"])
    if terminal in ("completed", "partial_success"):
        _ml_done("MILESTONE", detail=f"terminal={terminal}", milestone_id=milestone["id"][:12])
    else:
        _ml_fail("MILESTONE", error=f"terminal={terminal}", milestone_id=milestone["id"][:12])
    return terminal


async def _wait_for_terminal(session_id: str) -> str:
    """Poll every 5s until the session reaches a terminal state.
    Mirrors V2's _wait_for_session_completion. No timeout — sessions
    are given as long as they need. Recovery agent handles the
    hard-stop case (container died) separately.

    Bug #72: each poll iteration now heartbeats the PARENT session so
    the recovery sweep doesn't flag the parent as stuck just because
    its child took a long time to finish.

    Bug #26: under auto-kill-enabled false this is a wait-forever
    loop on a stuck child. With auto-kill off (the founder rule), that's
    intentional — only the user advances state. Operators monitoring
    the system can see the heartbeat and the child's state.
    """
    import contextvars as _cv

    import db as _db
    # Inherit the parent session id from the executing context if any —
    # spec_pipeline._execute_milestone runs under a session context that
    # we can read for heartbeat purposes. If not present, no-op.
    _parent_sid = None
    try:
        from v2.orchestration.action_dispatch import current_target_session_id_var as _tsv
        _parent_sid = _tsv.get(None)
    except Exception:
        pass
    from v2.states import SESSION_TERMINAL
    terminal = SESSION_TERMINAL  # single state source (P0.2)
    while True:
        sess = None
        try:
            sess = _db.get_v2_session_by_id(session_id)
        except Exception:
            pass
        if not sess:
            return "failed"  # session row vanished = treat as failed
        state = sess.get("state", "")
        if state in terminal:
            return state
        # Heartbeat the parent (#72) so recovery doesn't flag it stale.
        if _parent_sid:
            try:
                _db.heartbeat_v2_session(_parent_sid)
            except Exception:
                pass
        # Heartbeat the child too — its own recovery monitor uses
        # updated_at, and we don't want a long-running child to be
        # mis-flagged either.
        try:
            _db.heartbeat_v2_session(session_id)
        except Exception:
            pass
        await asyncio.sleep(5)


# ─────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────


def _spec_id_for_session(session_id: str) -> str:
    """Read spec_id from parent session's data."""
    import db as _db
    sess = _db.get_v2_session_by_id(session_id)
    if not sess:
        return ""
    data = sess.get("data") or {}
    if isinstance(data, str):
        import json as _j
        try:
            data = _j.loads(data)
        except Exception:
            data = {}
    return (data or {}).get("spec_id", "") or ""


def _is_session_active(session_id: str) -> bool:
    """Is the parent session still OK to continue execution? False
    means the user cancelled or the session was administratively
    closed — we must stop the loop.

    Bug #24: pre-fix a transient DB blip returned True (fail-open),
    which meant if the user typed ❌ and DB write succeeded but the
    next read flapped, the executor kept walking todos and creating
    PRs the user cancelled. Now we retry up to 3× before fail-opening,
    so a real cancel is much more likely to be observed.
    """
    import time as _t_ias

    import db as _db
    sess = None
    last_err = None
    for _attempt in range(3):
        try:
            sess = _db.get_v2_session_by_id(session_id)
            break
        except Exception as _ie:
            last_err = _ie
            _t_ias.sleep(0.2 * (_attempt + 1))
    if sess is None and last_err is not None:
        # Three transient failures in a row — log and fail-open. Better
        # to over-execute than abort a real spec on flaky DB.
        print(
            f"[spec_executor] _is_session_active: 3 retries failed for "
            f"{session_id[:8]} ({last_err!r}) — fail-open (continue)",
            flush=True,
        )
        return True
    if not sess:
        return False
    state = sess.get("state", "")
    return state not in ("completed", "failed", "cancelled", "expired")


def _load_projects(phone: str, tenant_id: str) -> dict:
    """Tenant-scoped workspace resolver (V1 orchestrator gone — P0.3)."""
    try:
        from identity.resolver import get_tenant_scoped_projects
        return get_tenant_scoped_projects(phone, tenant_id) or {}
    except Exception as e:
        print(f"[spec_executor] project resolver failed: {e}", flush=True)
        return {}


# ─────────────────────────────────────────────────────────────────────
# Final summary — user-facing outcome after all todos walked
# ─────────────────────────────────────────────────────────────────────


async def _send_final_summary(
    spec_id: str, session_id: str,
    phone: str, channel: str, chat_id: str, wa_send_func,
) -> None:
    from v2.spec import (
        get_spec,
        list_milestones_for_spec,
        list_todos_for_spec,
    )
    spec = get_spec(spec_id)
    todos = list_todos_for_spec(spec_id)
    milestones = list_milestones_for_spec(spec_id)

    prs = [m.get("pr_url") for m in milestones if (m.get("pr_url") or "").strip()]
    done_todos = [t for t in todos if t.get("state") == "completed"]
    failed_todos = [t for t in todos if t.get("state") == "failed"]
    total_todos = len(todos)
    spec_state = (spec or {}).get("state", "failed")

    if spec_state == "completed":
        msg = (
            f"✅ *All todos done.* "
            f"{len(done_todos)}/{total_todos} completed, "
            f"{len(prs)} PR{'s' if len(prs) != 1 else ''} opened."
        )
    elif spec_state == "partial_success":
        msg = (
            f"⚠️ *Partial success.* "
            f"{len(done_todos)}/{total_todos} todos done, "
            f"{len(failed_todos)} failed. "
            f"{len(prs)} PR{'s' if len(prs) != 1 else ''} opened."
        )
    else:
        msg = (
            f"❌ *Execution failed.* 0/{total_todos} todos completed. "
            f"Ask me to retry."
        )

    if prs:
        msg += "\n\n*PRs:*"
        for pr in prs[:10]:
            msg += f"\n• {pr}"

    try:
        await wa_send_func(phone, msg, channel, chat_id)
    except Exception as e:
        print(f"[spec_executor] summary send failed: {e}", flush=True)

    # Close the session now that the spec is terminal.
    # Bug #53: pre-fix `partial_success` was silently mapped to
    # "completed", so a spec where 4 of 7 milestones failed showed up as
    # ✅ done in the dashboard. Now we mirror partial_success faithfully.
    try:
        if spec_state == "completed":
            terminal = "completed"
        elif spec_state == "failed":
            terminal = "failed"
        elif spec_state == "partial_success":
            terminal = "partial_success"
        else:
            terminal = "completed"
        session_manager.close(session_id, terminal)
    except Exception as _close_err:
        print(f"[spec_executor] session close failed: {_close_err}", flush=True)


__all__ = ["execute_spec"]
