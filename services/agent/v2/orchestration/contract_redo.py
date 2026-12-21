"""v2/orchestration/contract_redo.py — the contract redo loop's plumbing, kept
out of the god-module (`spec_pipeline_v2.py`).

2026-09-06 audit: a route_lock / producer_completeness redo directive was put
in `todo_result["error"]` and never reached a model — the analyzer resumed on
its cached analysis, the planner short-circuited on the stored plan, and the
executor was called with `feedback=""`. Every redo re-ran the SAME task with
the SAME plan. Also, the DAG driver never wrote `auto_retry_count`, so every
gate saw attempt 1 and no redo budget ever engaged.
"""
from __future__ import annotations

from observability.logging import get_logger

_log = get_logger("squadcode.contract_redo")


def enforcement_attempt_no(session, todo_result: dict, idx: int, v2_data_reader) -> int:
    """The attempt number every contract gate budgets on: the larger of the
    persisted `auto_retry_count[idx]` (serial driver) and the attempt the
    DAG driver stamped on the result."""
    try:
        v2 = v2_data_reader(session) or {}
        # the DAG driver's own contract-redo counter, plus the serial driver's
        # `auto_retry_count` (the serial path clears it on success, so it stays
        # a truthful attempt number there)
        persisted = max(
            int((v2.get(DAG_ATTEMPT_KEY) or {}).get(str(idx), 1) or 1),
            int((v2.get("auto_retry_count") or {}).get(str(idx), 1) or 1))
    except Exception as e:  # noqa: BLE001
        _log.warning("enforcement_attempt_no_read_failed", idx=idx, error=str(e)[:120])
        persisted = 1
    try:
        stamped = int((todo_result or {}).get("attempt_no") or 1)
    except Exception as e:  # noqa: BLE001
        _log.debug("enforcement_attempt_no_unparseable", error=str(e)[:80])
        stamped = 1
    return max(persisted, stamped, 1)


# Every gate that puts a REDO directive in `todo_result["error"]`: the contract
# gates (`CONTRACT_ROUTE_LOCK_VIOLATION`, `CONTRACT_PRODUCER_MISSING`,
# `CONTRACT_ESCALATED`, …) and the two coherence gates. 2026-09-06 per-todo-
# gates audit: a ROUTE_/SELECTOR_COHERENCE_VIOLATION was retried as a GENERIC
# failure — 400-char cap on the directive, cached plan re-used, poisoned
# conversation kept — so the retry rebuilt the same break.
REDO_MARKERS = ("CONTRACT_", "ROUTE_COHERENCE_VIOLATION", "SELECTOR_COHERENCE_VIOLATION",
                "ROUTE_NOT_SERVED")

# The prefix `mark_contract_redo_replan` stamps on `milestone.data.plan_error`.
# The planner reads that column back (it has no access to the todo error), so
# the prefix is the marker that survives the round-trip.
PLAN_ERROR_PREFIX = "contract redo: "


def is_contract_redo(error) -> bool:
    s = str(error or "")
    return s.lstrip().startswith(PLAN_ERROR_PREFIX) or any(m in s for m in REDO_MARKERS)


def is_gate_redo_directive(error) -> bool:
    """STRICT: some LINE of the error IS a gate-issued redo directive (it starts
    with a marker), not merely a build failure whose text happens to contain a
    `CONTRACT_` symbol name.

    2026-09-06 round-2 skeptic: `is_contract_redo` scans for the SUBSTRING
    `CONTRACT_`, so a compile error naming `CONTRACT_STATUS_ENUM`, and
    contract_invalid's own relock plan_error, both rendered the planner header
    that says "your change was correct, keep the same files" — the opposite of
    what those failures need. Pure."""
    for line in str(error or "").splitlines():
        t = line.strip()
        if t.startswith(PLAN_ERROR_PREFIX):
            t = t[len(PLAN_ERROR_PREFIX):].strip()
        if t.startswith(REDO_MARKERS):
            return True
    return False


def contract_redo_feedback(prev_error) -> str:
    """The retry text for a contract/coherence redo: the directive WHOLE (the
    generic 400-char cap cut the BUILD line mid-path) under a wrapper that
    says "same change, only what the directive names"."""
    full = str(prev_error or "")
    if "CONTRACT_" in full:
        why = ("implemented the task but used a route/endpoint that does NOT "
               "match the cross-repo contract. Re-apply the SAME functional "
               "change; change ONLY what the directive below names (method + "
               "path, exactly, verbatim). Do not rename, pluralize or re-prefix "
               "anything else.")
    else:
        why = ("implemented the task but broke a coherence rule (a route a "
               "sibling project still calls, or a selector value the paired "
               "view never renders). Re-apply the SAME functional change and "
               "follow the directive below IN FULL; change nothing else.")
    return "CONTRACT REDO — the previous attempt " + why + "\n\n" + full[:4000]


def planner_redo_section(prev_error) -> str:
    """The planner's prior-failure section for a CONTRACT/coherence redo, or
    `""` for any other failure (the generic "DO NOT REPEAT IT / change your
    approach" text stays for those).

    2026-09-06 audit R-a — the pipeline told the model two opposite things on
    the SAME retry:
      * executor `user_message` (`contract_redo_feedback`):
        "Re-apply the SAME functional change; change ONLY what the directive
        names."
      * planner context (`_plan_milestone`'s prior-fail block):
        "YOUR PREVIOUS PLAN ATTEMPT ... FAILED — DO NOT REPEAT IT ... You MUST
        change your approach."
    A contract redo is the one failure class where the plan was RIGHT — the
    change landed, it just landed on the wrong route/selector. Telling the
    planner to change its approach threw the correct file set away and
    re-planned a different change, which then failed the gate again on a new
    route. This renders the redo-specific header instead, with the directive
    WHOLE (the caller used to clip it to 600 chars on top of the 400-char
    store cap). Pure — no I/O, no truncation."""
    if not is_gate_redo_directive(prev_error):
        return ""
    return (
        "\n\n## ⚠️ CONTRACT REDO — YOUR PREVIOUS PLAN BUILT THE RIGHT CHANGE "
        "ON THE WRONG ROUTE/SELECTOR\n"
        "The functional change was correct and is NOT in dispute. Keep the "
        "SAME files and the SAME approach; change ONLY what the directive "
        "below names (HTTP method + path, or selector value — exactly, "
        "verbatim).\n"
        "Do NOT re-scope, do NOT pick different files, do NOT switch approach: "
        "re-planning a different change is what turned the last redo into a "
        "second violation.\n\n"
        "Binding directive from the contract gate:\n"
        + str(prev_error or "")
        + "\n\nPlan the SAME change onto EXACTLY the route/selector named above."
    )


GENERIC_PLAN_FAILURE_BLOCK = (
    "\n\n## ⚠️ YOUR PREVIOUS PLAN ATTEMPT ON THIS MILESTONE FAILED — DO NOT REPEAT IT\n"
    "The last attempt failed with:\n"
    "    {reason}\n\n"
    "This is a CORRECTIVE retry. You MUST change your approach:\n"
    "  - If you named file paths / routes that don't exist, STOP — read the real "
    "files first (atlas_lookup / read_file) and name ONLY paths you have verified.\n"
    "  - If your last plan was EMPTY (no files_to_modify/create/delete and no "
    "marker), produce a CONCRETE plan now OR emit an honest NO_CHANGES_NEEDED / "
    "ASK_USER / BLOCKED with a SPECIFIC reason.\n"
    "  - Do NOT resubmit the plan that just failed."
)


def planner_prior_failure_context(planner_context: str, prev_error) -> str:
    """`planner_context` with the prior-failure block folded in.

    A gate-issued redo directive is PREPENDED: the planner context is clipped to
    `SQ_PLAN_CONTEXT_CHARS` (16k) in unified.py and an ordinary project's context
    is already 40k+, so an appended directive was cut in full and the planner
    never saw the route it had to build (2026-09-06 round-2 skeptic). Every other
    failure keeps the generic "change your approach" block, appended as before.
    Pure."""
    ctx = str(planner_context or "")
    redo = planner_redo_section(prev_error)
    if redo:
        return redo.lstrip("\n") + "\n\n" + ctx
    from v2.orchestration import zero_change_replan as _zcr  # noqa: PLC0415
    zc = _zcr.planner_section(prev_error)   # 2026-11-04: 0-file attempt evidence, PREPENDED (16k clip)
    if zc:
        return zc + "\n\n" + ctx
    return ctx + GENERIC_PLAN_FAILURE_BLOCK.format(reason=str(prev_error or "")[:600])


def execution_action_label(feedback) -> str:
    """The customer-visible verb on an execution start.

    2026-09-06 audit R-b: a CONTRACT REDO is an INTERNAL correction the
    pipeline issued to itself, but it arrives as `feedback`, so the customer
    was told "🔄 Revising" — i.e. that feedback they never sent was being
    applied, on a spec that from their side had not moved. Real customer
    revision feedback keeps "🔄 Revising"; an internal redo shows the ordinary
    "🔧 Running". Pure."""
    return ("🔄 Revising"
            if (feedback and not is_contract_redo(feedback)
                and not _is_pipeline_feedback(feedback))
            else "🔧 Running")


# Text the PIPELINE authors and hands back as `feedback` on an internal retry.
# The customer never wrote it, so it must never be labelled "Revising"
# (2026-09-06 round-2 skeptic: every generic AUTO-RETRY still said Revising).
_PIPELINE_FEEDBACK_MARKERS = (
    "AUTO-RETRY", "CONTRACT REDO", "Corrective directive from the previous attempt",
    "PREVIOUS ATTEMPT FAILED", "The previous attempt",
)


def _is_pipeline_feedback(feedback) -> bool:
    s = str(feedback or "")
    return any(m in s for m in _PIPELINE_FEEDBACK_MARKERS)


def record_retry_attempt(session: dict, idx: int, last_attempt_no: int) -> int:
    """Persist the attempt number the NEXT try runs as, so the DAG driver's
    readers agree with the serial driver's. Returns that number; never raises.

    2026-09-06 audit R-c: the DAG driver never wrote
    `auto_retry_count[str(idx)]` (only the serial `_after_todo_pipeline_
    result_v2` does), so on a DAG retry `_run_one_todo_full_pipeline_v2`'s
    `_attempt_rrp` — the number `plan_reuse_guard` and
    `planning_deescalation` budget on — read 1 forever, while
    `enforcement_attempt_no` (which also reads the result's stamped
    `attempt_no`) read the true 2/3. Two readers, two answers, one retry.
    Delegates to the existing durable bump used by the recovery re-kickoff
    (`retry_ladder.bump_rung_for_resume`): monotonic, writes
    `session.data.todo_pipeline_v2`, mirrors the in-memory session dict."""
    try:
        i, last = int(idx), int(last_attempt_no or 0)
    except (TypeError, ValueError) as e:
        _log.warning("dag_retry_attempt_unparseable", error=str(e)[:120])
        return 1
    if i < 0 or last < 1:
        return max(last, 1)
    # OWN key, never `auto_retry_count` (2026-09-06 round-2 skeptic): that key
    # is ALSO the per-spec retry budget, the plan-reuse lever and the model-rung
    # ladder, and the DAG driver has no success-clear. Writing it made six
    # successful DAG redos exhaust a spec's budget, hand a resumed todo a
    # stamped attempt of 3 — which silenced BOTH per-todo contract gates past
    # _MAX_REDOS, a false GREEN — and turn on plan reuse without escalating the
    # model. This key is read ONLY by the contract gates.
    v2 = _v2_bucket(session)
    counts = dict(v2.get(DAG_ATTEMPT_KEY) or {})
    # MONOTONIC: a re-drive with a stale `last_attempt_no` must never walk the
    # count backwards (the retry ladder's own rule).
    n = max(last + 1, int(counts.get(str(i)) or 1), 2)
    counts[str(i)] = n
    v2[DAG_ATTEMPT_KEY] = counts
    # In-memory FIRST: the gates of THIS attempt read the session dict, so a DB
    # outage must not make them read attempt 1 and re-issue a spent directive.
    data = session.setdefault("data", {}) if isinstance(session, dict) else None
    if isinstance(data, dict):
        data["todo_pipeline_v2"] = v2
    try:
        _persist_v2(session, v2)
    except Exception as e:  # noqa: BLE001
        _log.warning("dag_retry_attempt_write_failed", idx=i, error=str(e)[:150])
    _log.info("dag_retry_attempt_recorded", idx=i, attempt_no=n)
    return n


DAG_ATTEMPT_KEY = "contract_redo_attempts"


def _v2_bucket(session: dict) -> dict:
    data = session.get("data") if isinstance(session, dict) else None
    data = data if isinstance(data, dict) else {}
    v2 = data.get("todo_pipeline_v2")
    return dict(v2) if isinstance(v2, dict) else {}


def _persist_v2(session: dict, v2: dict) -> None:
    """Mirror the bucket into the in-memory session AND the durable row, using
    the pipeline's own writer so the shape and the mirroring stay in ONE place."""
    sid = (session or {}).get("id") or ""
    if not sid:
        return
    from v2.orchestration.spec_pipeline_v2 import _v2_persist  # noqa: PLC0415
    _v2_persist(sid, v2, session=session)


def mark_contract_redo_replan(milestone_id: str, prev_error: str) -> bool:
    """Stamp `data.plan_error` on a milestone so the planner RE-PLANS on the
    retry (it short-circuits on an existing plan with no plan_error) and
    `plan_reuse_guard` does not hand the wrong-route plan back. Never raises.

    2026-09-06 audit R-a: the directive was DOUBLE-truncated — 400 chars here
    and 600 again where the planner renders it — so the `BUILD <METHOD> <path>`
    line naming the exact route was cut mid-path and the planner re-planned
    onto a route it could not read. Stored WHOLE now (4000, the same budget
    `contract_redo_feedback` gives the executor); `planner_redo_section`
    renders it un-clipped."""
    if not milestone_id or not is_contract_redo(prev_error):
        return False
    try:
        import json  # noqa: PLC0415

        from db import get_cursor  # noqa: PLC0415
        with get_cursor() as cur:
            cur.execute(
                "UPDATE milestones SET data = COALESCE(data, '{}'::jsonb) || %s::jsonb "
                "WHERE id = %s",
                (json.dumps({"plan_error": PLAN_ERROR_PREFIX + str(prev_error)[:4000]}),
                 milestone_id),
            )
        return True
    except Exception as e:  # noqa: BLE001
        _log.warning("contract_redo_plan_error_write_failed",
                     mid=str(milestone_id)[:14], error=str(e)[:120])
        return False


def reset_failed_repair_workspace(*, spec_id: str, project_id: str, sha: str, ws_pool) -> bool:
    """A finalize repair re-run that was NOT ok must not leave its commit on
    the branch under a milestone restored to `complete`: reset the persistent
    workspace to the pre-repair commit. Never raises."""
    try:
        if not (spec_id and project_id and sha) or not ws_pool.is_enabled():
            return False
        ok = bool(ws_pool.reset_to_sha(ws_pool.workspace_path(spec_id, project_id), sha))
        _log.warning("xspec_repair_rerun_not_ok_workspace_reset", spec_id=spec_id[:14],
                     project=project_id[:14], sha=sha[:10], ok=ok)
        return ok
    except Exception as e:  # noqa: BLE001
        _log.warning("xspec_repair_workspace_reset_failed", error=str(e)[:160])
        return False


def enforce_crashed_result(empty: dict, err) -> dict:
    """STEP C wiring crashed: fail CLOSED (the status goes RED with reason
    enforce_crashed) instead of the old `resolved=True` empty result."""
    return {**(empty or {}), "resolved": False,
            "residual": [{"reason": "enforce_crashed", "contract_id": "", "error": str(err)[:200]}]}


# ── Serial-driver parity (2026-09-06 per-todo-gates audit) ──────────────────
# The serial completion handler (`_after_todo_pipeline_result_v2`) had three
# holes the DAG driver did not: (1) `reconcile_shipped_milestones` ran on
# EVERY not-ok todo — including a todo a contract gate had just REJECTED — so
# a rejected commit (ms.ok=True + commit_sha) was flipped `complete` anyway;
# (2) its retry feedback was the generic 500-char "try a different approach"
# (never `contract_redo_feedback`), so the directive never reached the model
# whole; (3) it had no conversation-drop at all, while the DAG driver drops
# the poisoned conversation on a `contract_` error.

# Gate rejections that must NEVER be read as "shipped": the gate flipped
# `ok=False` and put its directive in `error` — the milestones still carry the
# executor's own ok + commit_sha, which is exactly what the shipped-milestone
# reconcile keys on.
GATE_REJECTION_PREFIXES = REDO_MARKERS + ("contradicted_no_change", "VERBATIM_SPEC_VIOLATION")


def is_gate_rejection(error) -> bool:
    """True when ANY line of the todo error starts with a gate-rejection
    marker (route_lock / producer_completeness / CONTRACT_ESCALATED —
    appended after the real error — / revise contradiction / verbatim)."""
    for line in str(error or "").splitlines():
        s = line.strip()
        if s and s.startswith(GATE_REJECTION_PREFIXES):
            return True
    return False


def shipped_reconcile_allowed(todo_result: dict) -> bool:
    """Whether `reconcile_shipped_milestones` may flip this todo's individually
    shipped milestones to `complete`: only for a todo that is NOT ok (the ok
    path has its own completion block) AND was not rejected by a gate."""
    tr = todo_result or {}
    if tr.get("ok"):
        return False
    if is_gate_rejection(tr.get("error")):
        _log.warning("shipped_reconcile_skipped_gate_rejection",
                     error=str(tr.get("error") or "")[:120])
        return False
    return True


def wants_conversation_drop(todo_result: dict) -> bool:
    """DAG-driver retry: drop the prior attempt's persisted conversation when
    that attempt produced ZERO file changes or a gate issued a REDO directive.
    Reads the TODO-level error TOO — a gate writes its directive on the todo
    (`todo_result["error"]`), not on a milestone, so the milestone-only scan
    never saw a contract/coherence redo and the retry re-loaded the
    conversation that emitted the wrong route (2026-09-06 per-todo-gates
    audit). The historical lower-case `contract_` marker is kept."""
    tr = todo_result or {}
    for holder in [tr] + list(tr.get("milestones") or []):
        err = str((holder or {}).get("error") or "")
        low = err.lower()
        if ("0 file changes" in low or "produced 0 files" in low
                or "contract_" in low or is_contract_redo(err)):
            return True
    return False


# The feedback prefixes that are a DIRECTIVE from the pipeline, not a customer
# revision: `contract_redo_feedback` and every `_retry_feedback` / serial
# retry text.
CORRECTIVE_PREFIXES = ("CONTRACT REDO", "AUTO-RETRY")
CORRECTIVE_HEADING = "## Corrective directive from the previous attempt (binding)"


def feedback_section(feedback) -> list[str]:
    """The executor-prompt lines for `feedback`. A pipeline directive
    (`CONTRACT REDO …` / `AUTO-RETRY …`) is BINDING and the previous attempt
    was DISCARDED — it used to be injected as "Revision feedback from
    customer … on top of your previous work on this branch", so the model
    treated a contract redo as optional customer feedback and patched around
    edits that were no longer there (2026-09-06 per-todo-gates audit).
    Customer revision feedback keeps the historical heading."""
    fb = str(feedback or "")
    if fb.lstrip().startswith(CORRECTIVE_PREFIXES):
        return [
            CORRECTIVE_HEADING,
            fb,
            "",
            "The previous attempt was DISCARDED — none of its edits are on this "
            "branch. Implement the plan below IN FULL, applying the directive "
            "above exactly; it is not optional feedback.",
            "",
        ]
    return [
        "## Revision feedback from customer",
        fb,
        "",
        "Apply the above feedback on top of your previous work on this branch.",
        "",
    ]


def drop_conversations_for_redo(*, prev_error, spec_id: str, project_ids, ws_pool) -> list[str]:
    """Serial-driver conversation drop on a CONTRACT redo (the DAG driver's
    `contract_` trigger, mirrored): remove each touched project's persisted
    `_squadcode_conversation.json` so the retry does not re-load the attempt
    that emitted the wrong route. Returns the workspaces it cleared. Never
    raises."""
    if not is_contract_redo(prev_error):
        return []
    dropped: list[str] = []
    try:
        import os  # noqa: PLC0415
        if not spec_id or not ws_pool.is_enabled():
            return []
        for pid in (project_ids or []):
            if not pid:
                continue
            ws = ws_pool.workspace_path(spec_id, pid)
            conv = os.path.join(ws, ".git", "_squadcode_conversation.json")
            try:
                if os.path.isfile(conv):
                    os.remove(conv)
                    dropped.append(ws)
            except OSError as e:
                _log.warning("contract_redo_conversation_drop_failed",
                             project=str(pid)[:14], error=str(e)[:120])
        if dropped:
            _log.warning("contract_redo_conversation_dropped", spec_id=str(spec_id)[:14],
                         projects=[str(p)[:14] for p in (project_ids or [])])
    except Exception as e:  # noqa: BLE001
        _log.warning("contract_redo_conversation_drop_wrapper_failed", error=str(e)[:120])
    return dropped
