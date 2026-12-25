"""
v2/orchestration/spec_pipeline_v2.py — per-todo serial pipeline.

The legacy 3-phase batch pipeline (`analyses → plans → execution`) lives
in `spec_pipeline.py`. This module is the alternative driver that runs
each todo as a complete pipeline (analyze + plan + execute) before
the next todo starts. Cross-project work within a single todo runs in
parallel; cross-todo is strictly serial.

Founder rule (2026-05-06):
  - Each todo's analysis must see the committed state of all previous
    todos in this spec.
  - Within one todo, milestones across projects run in parallel
    (e.g. backend + frontend).
  - Across todos, strict serial: todo N+1 waits for todo N's full
    pipeline (including preview approval) to complete.
  - Approval gate fires ONCE per todo, at the preview stage.
    Analysis and plans are informational.

Customer flow:
    ✅ Spec approved. Working through N todos one at a time.

    ═════ Todo 1/N: <description> ═════
    🔍 Todo 1/N — analyzing across <K> project(s)...
    📝 Todo 1/N — planning <project>...    (× K, in parallel)
    ⚙️  Todo 1/N — building <project>...   (× K, in parallel)
    ✅ Todo 1/N preview ready:
       <project A>: https://...
       <project B>: https://...
       Reply ✅ to continue, 📝 <feedback> to revise, ❌ to cancel
    ↓ user replies ✅
    ═════ Todo 2/N: <description> ═════
    🔍 Todo 2/N — analyzing... (sees todo 1's commits)
    ...
    ↓ all todos complete
    ✅ Spec done — opened M PR(s).

Data shape (session.data["todo_pipeline_v2"]):

    {
        "version":              "v2",
        "spec_id":              "<spec id>",
        "todo_ids":             ["t1", "t2", ..., "tN"],
        "todo_idx":             0,
        "total":                N,
        "branches_per_project": [                       # list-of-pairs!
            ["<pid_A>", "<branch_A>"],
            ["<pid_B>", "<branch_B>"],
        ],
        "last_touch_per_project": [                     # list-of-pairs!
            ["<pid_A>", <last_touch_idx>],
            ["<pid_B>", <last_touch_idx>],
        ],
        "completed_todos": [
            {
                "todo_id":    "<id>",
                "ok":         True,
                "milestones": [
                    {
                        "milestone_id": "...",
                        "project_id":   "...",
                        "project_name": "...",
                        "ok":           True,
                        "branch":       "...",
                        "preview_url":  "...",
                        "files_changed": [...],
                        "diff_stat":    "...",
                        "error":        "",
                    },
                ],
            },
        ],
        "parked_at":            <ts>,
        "failure_pending":      False,
        "failure_retry_idx":    None,
    }

Routing:
  - `on_spec_approved` in `spec_pipeline.py` checks
    per-todo-pipeline-v2 and dispatches here when set.
  - `on_preview_reply` in `spec_pipeline.py` checks for the
    `todo_pipeline_v2` key in session.data and dispatches to
    `on_preview_reply_v2` when present.

Gating:
  - Default OFF (per-todo-pipeline-v2 0`). Flip to `1` to enable.
  - In-flight specs continue on whichever path they started on.
  - Legacy `serial_chain` data shape is never touched by this module.

This module composes existing primitives (`_analyze_todo`,
`_plan_milestone`, `_run_one_serial_todo`, etc.) — it does not
re-implement them. See `feedback_serial_analyses` and
`feedback_per_todo_pipeline` memories.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import time
from contextvars import ContextVar
from typing import Callable, Optional

from observability.log_privacy import text_meta
from v2 import progress_i18n as _progress  # customer lines in the reader's language
from v2 import workspace_pool as _ws_pool
from v2.contracts.persist_ids import dag_inputs as _dag_inputs
from v2.orchestration import card_truth as _ct  # cardfix 2026-11-09: per-step truth on the final card
from v2.orchestration import failure_copy as _fcopy
from v2.orchestration import finalize_lock as _flock
from v2.orchestration import manual_steps as _manual
from v2.orchestration import result_card as _onecard  # 2026-11-03: ONE final result card
from v2.orchestration import success_gate as _sgate
from v2.orchestration.pr_body_truth import union_ms_files as _pbt_union  # howtouse 2026-11-10: PR files = whole PR

# Re-entry guard for _kickoff_todo_v2 — distinguishes legitimate
# same-async-stack recursion (e.g. the kickoff that advances to the
# next idx, called via `await _kickoff_todo_v2(...)`) from cross-task
# or cross-container duplicates. The DB session-lock (047) handles the
# latter; this ContextVar handles the former without an extra DB hit
# and without double-releasing the lock.
_KICKOFF_IN_PROGRESS_SIDS: ContextVar[frozenset[str]] = ContextVar(
    "kickoff_in_progress_sids", default=frozenset()
)

# Local imports — typed lazily for clarity. spec_pipeline.py is the
# legacy driver; we import its primitives but never call its top-level
# entry points.
from v2 import attachment_context as _attctx
from v2 import external_action_detector as _ead  # flagship3: precision-checked out-of-repo actions
from v2 import security_note as _secnote
from v2 import todo_messages as _tm
from v2.contracts import contract_receipts as _rc
from v2.contracts import drift_explain as _dx
from v2.contracts import jev_contract as _jc
from v2.contracts import merge_guard as _cg
from v2.contracts import p2_repair as _p2r  # F4/F5 2026-11-09
from v2.contracts.commit_gate import todo_order_idx as _toi
from v2.contracts.residual_detail import xspec_residual_detail
from v2.orchestration import merge_plan as _mplan
from v2.orchestration import todo_announce as _ta
from v2.orchestration.todo_announce import (
    react_to_todo as _react_to_todo,
)
from v2.orchestration.todo_announce import (
    todo_finished as _todo_finished,
)
from v2.orchestration.todo_announce import (
    todo_reactions_enabled as _todo_reactions_enabled,
)
from v2.orchestration.todo_announce import (
    todo_started as _todo_started,
)
from workspace.child_env import git_auth_env
from workspace.child_env import scrubbed_run as _scrubbed_run

from . import contract_redo as _cr
from . import finalize_contracts as _fc
from . import planner_park as _pp
from . import siel_hooks  # SIEL Week-1 passive telemetry (§5) — observation-only
from . import spec_pipeline as _sp
from . import zero_change_replan as _zcr  # 2026-11-04: a 0-file attempt re-plans with the evidence
from .premise_guard import with_question_rules as _pg_rules

# ═════════════════════════════════════════════════════════════════════
# Constants & helpers
# ═════════════════════════════════════════════════════════════════════


def _base_branch_of(project: dict, project_id: str = "") -> str:
    """The project's base branch for diffs/evidence: configured if it exists on
    GitHub, else the repo's default (workspace/branch_resolver.py, 2026-11-01)."""
    try:
        from initiatives.store import _github_names  # noqa: PLC0415
        from workspace.branch_resolver import resolve_clone_branch  # noqa: PLC0415
        gh = (_github_names((project or {}).get("repos")) or [""])[0]
        if gh:
            return resolve_clone_branch(gh, (project or {}).get("default_branch"),
                                        project_id=project_id or (project or {}).get("id") or "",
                                        site="spec_preflight")
    except Exception as e:  # noqa: BLE001
        print(f"[spec_pipeline_v2] base branch resolve failed: {e}", flush=True)
    return str((project or {}).get("default_branch") or "main")


def _v2_log():
    """Structured logger (lazy import — avoids an import cycle at module load,
    mirrors contract_registry._reg_log). New non-fatal handlers log through this
    instead of print() so they don't spend the print budget or read as silent."""
    from observability.logging import get_logger  # noqa: PLC0415
    return get_logger("squadcode.spec_pipeline_v2")


def is_v2_enabled() -> bool:
    """Read the feature flag. Default OFF."""
    return True


def _v2_data_from_session(session: dict) -> dict:
    """Pull the v2 dict out of `session.data`. `{}` if not present."""
    raw = session.get("data") or {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            raw = {}
    return raw.get("todo_pipeline_v2") or {}


def _v2_persist(sid: str, v2_dict: dict, session: dict | None = None) -> None:
    """Persist the full v2 dict to `session.data["todo_pipeline_v2"]`.

    *** Deep-merge gotcha ***
    `db.update_v2_session` runs a recursive deep-merge on the `data`
    JSONB column (see `db._deep_merge_dicts`):
      - dict-vs-dict at the same key → merged (sibling keys preserved)
      - list-vs-list                  → replaced wholesale
      - scalar                        → replaced

    For revise (which truncates branches/completed_todos), we MUST be
    able to remove keys cleanly. Keep mutable mappings inside this dict
    as **lists** (e.g. `branches_per_project` is a list of [pid, branch]
    pairs, not a dict). Lists are replaced wholesale by deep-merge, so
    revise cannot leak stale per-project state from a failed attempt.

    Do not change a list field to a dict here without verifying the
    revise path still produces a clean reset.

    *** In-memory session sync ***
    `session_manager.update` writes to PostgreSQL but does NOT mutate
    the in-memory `session` dict the v2 driver passes around. If the
    caller hands us its session, mirror the write into it so downstream
    `session["data"]["todo_pipeline_v2"]` reads see fresh state without
    a DB round-trip.

    Why this matters: `run_per_todo_pipeline_serial_v2` persists the
    initial v2 state and then calls `_kickoff_todo_v2(session=session)`.
    If we don't mirror, kickoff reads the OLD (empty) session.data and
    bails with "missing v2 state — refusing to run" (2026-05-06 prod
    incident: customer's 7-todo spec died at this exact spot).
    """
    from . import session_manager  # noqa: PLC0415  — local to avoid cycle
    session_manager.update(sid, data={"todo_pipeline_v2": v2_dict})
    if session is not None:
        data = session.get("data") or {}
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except Exception:
                data = {}
        data["todo_pipeline_v2"] = v2_dict
        session["data"] = data


def _get_todo(todo_id: str) -> dict | None:
    """Fetch one todo by ID. v2.spec exposes `list_todos_for_spec` and
    raw helpers but not a singular getter — adding one here keeps the
    diff scoped to this module. Returns None on missing/error.

    History (2026-05-06): the previous version did `from v2.spec import
    get_todo`, which doesn't exist — crashed every approval with
    ImportError. Use this helper instead.
    """
    if not todo_id:
        return None
    # ── 2026-05-18 (Phase E: E7) ──
    # Pre-fix: any DB error returned None, the caller's "todo vanished
    # from DB" path then permanently marked the todo failed. A 1-second
    # DB blip silently destroyed an approved todo. Now: retry 2× with
    # short backoff before deciding "vanished" — a row-not-found result
    # (None from fetchone) genuinely means the row is gone, vs an
    # exception which means the DB couldn't be queried.
    last_err: Exception | None = None
    for _attempt in range(3):
        try:
            from db import get_cursor  # noqa: PLC0415
            with get_cursor() as cur:
                cur.execute(
                    "SELECT * FROM todos WHERE id = %s",
                    (todo_id,),
                )
                row = cur.fetchone()
                return dict(row) if row else None
        except Exception as e:
            last_err = e
            if _attempt < 2:
                import time as _t_dbe
                _t_dbe.sleep(0.2 * (_attempt + 1))
                continue
    # Three attempts failed — log loudly. Caller still gets None so
    # they don't crash, but at least admin can see DB blips in the log.
    print(
        f"[pipeline-v2] _get_todo({todo_id[:12]}) FAILED after 3 attempts "
        f"(treating as vanished — admin should check DB health): "
        f"{last_err}",
        flush=True,
    )
    return None


def _pairs_to_dict(pairs: list) -> dict:
    """Convert a [[k, v], ...] list-of-pairs to a dict. Tolerant of
    `None` and of malformed entries (skipped silently)."""
    out: dict = {}
    for entry in (pairs or []):
        if isinstance(entry, (list, tuple)) and len(entry) == 2:
            k, v = entry
            if k is not None:
                out[str(k)] = v
    return out


def _dict_to_pairs(d: dict) -> list:
    """Convert a dict to a deterministic [[k, v], ...] list-of-pairs.
    Sorted by key so the persisted JSON is stable across writes (helps
    diffing v2 state across log lines)."""
    return [[k, v] for k, v in sorted((d or {}).items())]


# ─────────────────────────────────────────────────────────────────────
# Phase 4 — DAG-aware layer advancement (expert build-strategy plan)
# ─────────────────────────────────────────────────────────────────────
# Expert plan: "Todos grouped into execution layers (topological levels).
# Independent todos run in parallel branches/worktrees. Dependent todos
# run serially inside their chain." Layers come from
# `spec.dag.layers = [[node_ids], [node_ids], ...]` where each inner
# list is one topological layer. Within a layer, todos are independent.
# Across layers, the i-th depends on some subset of the (i-1)-th.
#
# Phase 4 v1 (this commit): SERIAL advancement IN topological layer
# order. Replaces the legacy `idx + 1` advancement with
# `_next_idx_from_dag`. The DAG ordering is consumed (a [[0],[1],[2,6],
# [3],...] DAG executes as 0 → 1 → 2 → 6 → 3 → ...). Layer-boundary
# crossings are surfaced via `_is_layer_boundary` so Phase 5's L2
# affected-module build can hook in after the last todo of each layer.
#
# Phase 4 v2 (future commit): parallel-within-layer via asyncio.gather
# once the in-memory state writes (`_v2_persist`) are migrated to
# field-level atomic JSONB updates (the cascade-cause pattern below
# is the template). The current full-dict overwrite would race under
# parallel writers.


def _layer_for_idx(layers: list, idx: int) -> int:
    """Return the 0-based layer index that contains todo `idx`. -1 if
    not found (shouldn't happen with a correct DAG — defensive)."""
    for layer_pos, layer in enumerate(layers or []):
        if idx in layer:
            return layer_pos
    return -1


def _next_idx_from_dag(v2: dict, current_idx: int) -> int | None:
    """Compute the NEXT todo idx to run, in topological-layer order.

    Returns the next idx, or None when all todos have run.

    When the DAG is missing / empty / single-layer, falls back to
    `current_idx + 1` (legacy serial-by-idx flow). This means a spec
    with NO DAG behaves identically to before — Phase 4 is additive.

    Within a layer, todos advance in sorted-idx order. After the last
    todo in a layer, the next layer's first idx (sorted) is returned.
    """
    total = int(v2.get("total", 0))
    dag = v2.get("dag") or {}
    layers = dag.get("layers") or []

    # No DAG / empty / all-in-one-layer → legacy idx+1
    if not layers or len(layers) == 1:
        nxt = current_idx + 1
        return nxt if nxt < total else None

    current_layer = _layer_for_idx(layers, current_idx)
    if current_layer < 0:
        # Defensive: idx not found in any layer. Fall back to legacy.
        nxt = current_idx + 1
        return nxt if nxt < total else None

    # Within-layer advancement (sorted order is stable + deterministic)
    sorted_layer = sorted(layers[current_layer])
    pos = sorted_layer.index(current_idx)
    if pos + 1 < len(sorted_layer):
        return int(sorted_layer[pos + 1])

    # Last todo in current layer → advance to next layer
    for next_layer_pos in range(current_layer + 1, len(layers)):
        next_layer = layers[next_layer_pos]
        if next_layer:
            return int(sorted(next_layer)[0])

    # No more layers → done
    return None


def _is_layer_boundary(v2: dict, just_completed_idx: int) -> tuple[bool, int]:
    """Return (is_last_in_layer, layer_idx).

    Used after a todo completes so the caller can fire L2 affected-
    module build (Phase 5) ONLY at the end of each topological layer,
    not after every single todo. When DAG is missing, returns (True, 0)
    so the legacy single-layer behavior runs L2 once at spec end —
    callers that only want layer-boundary signals should also check
    that there's a NEXT layer to enter (i.e. _next_idx_from_dag != None).
    """
    dag = v2.get("dag") or {}
    layers = dag.get("layers") or []
    if not layers:
        return (True, 0)

    layer_idx = _layer_for_idx(layers, just_completed_idx)
    if layer_idx < 0:
        return (True, 0)

    sorted_layer = sorted(layers[layer_idx])
    is_last = sorted_layer and sorted_layer[-1] == just_completed_idx
    return (bool(is_last), layer_idx)


def _projects_touched_in_layer(v2: dict, layer_idx: int) -> list[str]:
    """Return the distinct project_ids touched by todos in the given
    DAG layer. Used by Phase 5 (L2 affected-module build) to know
    which projects to rebuild after a layer completes.

    Reads from v2.completed_todos so it sees the OUTCOME (which
    project_ids each todo's milestones actually touched), not just
    the spec's declared edit_project_ids — those can drift if the
    executor's tooling decided to skip a project mid-run.
    """
    dag = v2.get("dag") or {}
    layers = dag.get("layers") or []
    if layer_idx < 0 or layer_idx >= len(layers):
        return []
    layer_idxs = set(layers[layer_idx])

    seen: set[str] = set()
    for ct in (v2.get("completed_todos") or []):
        if not isinstance(ct, dict):
            continue
        if ct.get("idx") not in layer_idxs:
            continue
        for m in (ct.get("milestones") or []):
            pid = (m or {}).get("project_id") if isinstance(m, dict) else None
            if pid:
                seen.add(str(pid))
    return sorted(seen)


def _atomic_append_recent_failure_cause(sid: str, idx: int, cause: str) -> list | None:
    """SQL-atomic append to `data.todo_pipeline_v2.recent_failure_causes`.

    Returns the post-append list (which the cascade-abort check then
    inspects), or `None` on DB error (caller falls back to in-memory
    read-modify-write).

    ── 2026-05-18 (Phase B: B6) ──
    Pre-fix: cascade-abort accumulator was a Python read-modify-write
    over a JSONB array. Two coroutines concurrently appending a
    failure cause both read the same starting list, both appended
    their entry locally, both wrote their version — last-writer-wins
    drops one failure. Cascade-abort then missed the streak and the
    spec burned its retry budget on a doomed task. This helper uses
    `jsonb_set(... || %s::jsonb)` so the append is a single atomic
    UPDATE that doesn't lose concurrent writes.

    Trim policy: we DON'T trim on every write (the cascade check only
    looks at the trailing window, so unbounded growth doesn't affect
    correctness in the short term). A separate periodic cleanup can
    cap the array length when it matters; in practice with 5-10
    failures per spec the array stays small.
    """
    import json
    try:
        from db import get_cursor  # noqa: PLC0415
        entry = json.dumps([{"idx": int(idx), "cause": str(cause or "unknown")}])
        with get_cursor() as cur:
            cur.execute(
                """
                UPDATE v2_sessions
                   SET data = jsonb_set(
                       COALESCE(data, '{}'::jsonb),
                       '{todo_pipeline_v2,recent_failure_causes}',
                       COALESCE(
                           data->'todo_pipeline_v2'->'recent_failure_causes',
                           '[]'::jsonb
                       ) || %s::jsonb,
                       true
                   )
                 WHERE id = %s
                RETURNING data->'todo_pipeline_v2'->'recent_failure_causes'
                """,
                (entry, sid),
            )
            row = cur.fetchone()
            if not row:
                return None
            # psycopg2 returns JSONB as Python list/dict already.
            value = row.get("recent_failure_causes") if isinstance(row, dict) else row[0]
            if isinstance(value, list):
                return value
            return None
    except Exception as e:
        print(
            f"[pipeline-v2] atomic recent_failure_causes append failed "
            f"(falling back to in-memory): {e}",
            flush=True,
        )
        return None


# ─────────────────────────────────────────────────────────────────────
# Cascade-abort: detect doomed specs and refuse to keep burning $
# ─────────────────────────────────────────────────────────────────────

# Regex-ish patterns → coarse failure-cause keys. Returns "unknown" for
# anything that doesn't match; "unknown" causes are NOT counted toward
# the cascade threshold (we don't want to abort on a one-off transient).
_CASCADE_CAUSE_PATTERNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("manual_step", ("manual_step_required",)),  # 2026-10-21 settings outside the code (manual_steps.py)
    # 2026-11-04 (zero_change_replan.py): every attempt wrote 0 files — the real
    # reason (tool timeouts / slow scaffolding) rides in the error; FIRST so the
    # embedded command text (e.g. "dotnet restore") can't fall into "build".
    # Existing executor_no_writes key: owner-mapped + cascade-exempt.
    ("executor_no_writes", ("zero_change_exhausted:",)),
    # ── OUR side — internal hiccup, customer's setup is fine ──
    # Token bridge timed out, async worker hung mid-stage, etc.
    # These get a NEUTRAL customer message — never blame the customer
    # for an internal failure. Order matters: app_token /
    # heartbeat_stall must classify BEFORE the generic "auth" /
    # "clone" buckets, since the upstream errors can superficially
    # look like auth failures.
    ("app_token", (
        "app_token_unavailable", "apptokenunavailable",
    )),
    # Originally tagged `worker_crash` based on a now-removed log
    # phrase. Renamed to `heartbeat_stall` because the sweep does NOT
    # actually know the cause is a crash — it only knows the
    # milestone heartbeat went silent. Customer-facing blurb stays
    # neutral; ops-facing log stays factual.
    # Ops janitor retired a milestone/spec/todo that sat non-terminal
    # >24h after its parent resolved — NOT a work failure, an
    # accumulation cleanup. This is the single LARGEST bucket in the
    # milestones table (211/402 failed rows in the 30d window that
    # surfaced this fix), and conflating it with real plan failures made
    # the milestone fail-rate read ~53% when the planner's true fault
    # rate is ~3-4%. Classify it FIRST so it never falls into a work
    # bucket. Must precede heartbeat_stall (a zombie row can also carry
    # a stale "no heartbeat" string from when it first stalled).
    ("zombie_sweep", (
        "zombie_sweep",                   # all recovery_agent variants
        "non-terminal >24h",
        "manually retired by ops",
    )),
    ("heartbeat_stall", (
        "no heartbeat in",                # new (sweep emits this)
        "sweep marked failed",            # new
        "stalled in planning",            # legacy log lines
        "stalled in executing",           # legacy log lines
        "stalled in",                     # legacy
        "likely worker crash",            # legacy — patterns kept so
                                          # in-flight historical rows
                                          # still classify correctly.
    )),
    # ── Customer side — actionable on their end ──
    # Executor guard fired: auth went bad MID-milestone (a prior read
    # auth-failed and we refused to keep writing). This is a precise
    # actionable bucket — must match BEFORE the generic "auth" bucket
    # below because the generic one would catch the embedded
    # "PullAuthError" / "Invalid username or token" substring too.
    # 2026-06-07 incident class (see workspace/local_repo.py:
    # ExecutorAuthDegraded docstring).
    ("auth_degraded", (
        "executorautderaded", "executorauthdegraded",
        "auth_degraded:",
        "auth_error_do_not_proceed",
    )),
    # GitHub auth — token rotated/revoked/scope-wrong/expired
    ("auth", (
        "pullautherror", "invalid username or token", "authentication failed",
        "could not read username", "permission denied",
        "support for password authentication was removed",
        "remote: write access not granted",
    )),
    # 2026-09-24: a legitimate planner clarification the customer never answered
    # (resent/TTL-lapsed). Own bucket, matched BEFORE repo_missing so it's never
    # `unknown` nor mislabeled `repo_missing` on a "404" the question mentioned.
    ("clarification_unanswered", (
        "clarification_unanswered",
    )),
    # Repo gone / renamed / never existed. (Bare "404" removed 2026-09-24 — it
    # false-matched any failure text merely mentioning 404; the two phrases below
    # are unambiguous, so nothing real is lost.)
    ("repo_missing", (
        "repository not found", "could not find remote repository",
    )),
    # Clone permanently failed (covers anything not in auth/repo_missing
    # bucket but still a clone failure)
    ("clone", (
        "clonefailedpermanently", "all repos for project",
        "failed to clone",
    )),
    # CodeBuild / preflight — wrong SDK, wrong runtime, install failed,
    # build phase failed
    ("build", (
        "preflight_red", "codebuild status=failed",
        "netsdk1045", "dotnet restore",
        "command_execution_error", "exit status 1",
        "the current .net sdk does not support",
    )),
    # Persistent workspace pool got into a state we can't recover from
    ("workspace_state", (
        "workspace has no .git", "no commits to verify",
        "no commits to push",
    )),
    # 2026-09-11 (spec_ad2f27bd): planner asked the customer for a URL / path /
    # endpoint the request ALREADY contained. Stamped by clarification_guard at
    # the ask_user emit point. Classifies BEFORE planner_blocked so SISA sees it
    # as a squad-owned defect instead of an ordinary, invisible clarification.
    ("redundant_clarification", (
        "redundant_clarification",
    )),
    # 2026-10-14 (spec_e4a920d5): the per-todo planner hit the per-conversation
    # clarification budget and we STOPPED re-asking instead of looping (the 66-
    # round re-ask). Own bucket so it reads as a squad-owned "we asked too much"
    # signal (SISA + honest customer copy), not a blind unknown.
    ("clarification_budget_exhausted", (
        "clarification_budget_exhausted",
    )),
    # Planner refused to plan — usually research-shaped todo leaking through
    ("planner_blocked", (
        "planner_emitted_empty_plan", "planner blocked",
        "plan_parse_failed", "plan_missing_executor_brief",
        # 2026-08-08: robustness — classify the empty-plan failure even when
        # the internal code-name is stripped/reworded before it reaches the
        # customer renderer (prod spec_db2779: the v1 todo's empty-plan glitch
        # fell through to the generic "didn't land — send again" message).
        "machine_plan has no",
        "research-only or placeholder",
    )),
    # 2026-10-14 (spec_984af46a0, Example course englishName — Backend v1 .NET):
    # the executor burned 18-36 rounds READING/searching the repo and wrote ZERO
    # files across all 3 attempts → Gate-3 "execution produced 0 file changes".
    # With no pattern this classified `unknown`, so (a) the customer saw the
    # generic "didn't land — send again", and (b) exhaustion_error's cross-attempt
    # stash refused to preserve it (`unknown` is in its _SKIP_CAUSES) → the final
    # milestone collapsed to the literal "exhausted retries". Its own bucket so
    # SISA sees the real cause AND the stash carries it forward. Distinct from
    # planner_blocked (there a PLAN never formed; here a plan existed and the
    # executor just never emitted the edits) — matched AFTER it so a genuine
    # empty plan still classifies as planner_blocked. Patterns are the FULL
    # emitter strings (gates.py "execution produced 0 file changes",
    # executor.py "produced no file changes") — NOT a bare "0 file changes",
    # which would substring-match "10 file changes" (a successful large diff).
    ("executor_no_writes", (
        "execution produced 0 file changes",
        "produced 0 files",
        "produced no file changes",
    )),
    ("executor_docs_only", ("only created documentation files",)),  # 2026-10-21 superagent: GATE 3 docs-only was unknown
    # 2026-07-11 (spec_edf2db40): the plan-vs-reality gate rejected a
    # plan that cited files which don't exist (planner hallucinated
    # plausible C# paths, ignoring discovery's grounded root cause).
    # Its own bucket so a repeated hallucination is a KNOWN cause (was
    # "unknown" → cascade-abort skipped it → burned all 3 retries on the
    # identical deterministic failure). The retry now injects the real
    # missing-file list + escalates the model (see _kickoff_todo_v2).
    ("plan_hallucinated_files", (
        "plan_verify_failed", "cites file(s) that do not exist",
        "does not match the codebase",
    )),
    # 2026-07-12 (spec_9c73c977): the delivery renamed identifiers the
    # customer pasted literally (isActive→active etc.). Known cause so the
    # cascade detector sees a repeated violation instead of "unknown".
    ("verbatim_spec_violation", (
        "verbatim_spec_violation",
    )),
    # 2026-06-09 — analyzer / planner LLM produced empty output across
    # every chain rung. Customer needs to know the task was attempted
    # and didn't land, NOT the internal failure string.
    ("analyzer_empty", (
        "analysis produced no output",
        "every model in the planning chain failed",
        "every model in the analysis chain failed",
        "no output from model",
        "chain exhausted",
    )),
    # Planner-stage customer-summary validator caught engineering tokens
    # (file paths / table names / cli commands) and walked the chain.
    # If it escaped here, every model emitted the same shape.
    ("planner_summary_dirty", (
        "customer_summary_engineering_changelog",
        "forbidden engineering tokens",
    )),
    # Analyzer's `validate_analysis` gate rejected the output for being
    # too short / preamble-only / not actionable.
    ("analyzer_gate_blocked", (
        "analysis blocked",
        "analysis too short",
        "preamble only", "preamble loop",
        "rejected by classifier",
    )),
    # Stall guard / 30-min sweep killed an idle milestone.
    ("stalled", (
        "no heartbeat in", "sweep marked failed",
        "stalled — no tool progress",
    )),
    # 2026-10-17 (SISA — contract-redo exhaustion blind spot): when a
    # contract-enforcement gate flips a todo to an internal re-do, it stamps
    # todo_result["error"] with a directive whose first token is a stable
    # uppercase marker (the REDO_MARKERS family, v2/orchestration/contract_redo.py).
    # If that directive is the TERMINAL error — either it was the error on the
    # last forcing attempt, or (the LIVE path, spec_984af46a0f384f2d) it was the
    # error on attempts 1-2 and then exhaustion_error.stash_last_real_error
    # REFUSED to preserve it because it classified "unknown" (in that module's
    # _SKIP_CAUSES), so the final empty error collapsed to "exhausted retries" —
    # it matched NOTHING above → `unknown`. That hid a real executor-compliance
    # failure (the producer built nothing for a required endpoint / drifted a
    # route / broke a sibling's route or selector across EVERY redo) from SISA's
    # squad backlog and fed the ledger's blind bucket, and the customer got the
    # generic "didn't land". This is the exact blind-spot class exhaustion_error.py
    # documents and blesses closing by adding a classifier pattern (mirrors the
    # executor_no_writes #608 and plan_hallucinated_files fixes).
    #
    # Mapped to the EXISTING `executor_no_writes` cause (NOT a new key): the owner
    # map CAUSE_OWNER lives in observability/failure_ledger.py, a DENY_PATH
    # (self_dev_scope.py), so a brand-new cause would land owner="unknown" and
    # improve nothing. Of the executor-owned causes, this one fits — the executor
    # produced no contract-satisfying code across all redos, nothing was pushed
    # (a not-ok todo ends failed + NO push), and its customer blurb ("couldn't
    # complete the edits automatically … resend as a smaller, more specific change,
    # e.g. the single … endpoint to touch") is honest for all six markers. Owner
    # ("executor","squad") is correct for every one; the raw directive marker
    # stays in the stamped milestone error so the sub-cause survives in the ledger
    # samples. Inherits executor_no_writes' cascade-EXEMPTION (so this is pure
    # attribution — no cascade-abort behavior change vs today's unknown). One
    # lifecycle delta to note: once the stash stamps the directive as the error,
    # shipped_reconcile_allowed (contract_redo.py) will — correctly, per its own
    # intent — refuse to reconcile that gate-rejected todo's milestones to
    # complete (previously the "exhausted retries" literal slipped through).
    # FOLLOW-UP (founder-track, needs the DENY'd CAUSE_OWNER): a dedicated
    # `contract_redo_exhausted` key so the backlog ranks it as its own class.
    # Matched on the specific marker tokens (lowercased); NOT the bare "contract_"
    # prefix (the 2026-09-06 CONTRACT_STATUS_ENUM false-match lesson).
    ("executor_no_writes", (
        "contract_producer_missing",
        "contract_route_lock_violation",
        "contract_escalated",
        "route_coherence_violation",
        "selector_coherence_violation",
        "route_not_served",
    )),
)

# Customer-facing message per cause. NEVER expose internal jargon:
# no "token", no "App", no "worker", no "asyncio", no stack-trace
# terminology. The customer installed what we asked them to install;
# if our side hiccups, that's our problem to recover from, not
# theirs to debug.
_CASCADE_CUSTOMER_BLURB: dict[str, str] = {
    "app_token":       "Squad hit a temporary issue while "
                       "preparing your repositories — please send the "
                       "task again in a few minutes",
    "heartbeat_stall": "the task got interrupted mid-run inside Squad — "
                       "please send it again in a few minutes",
    # 2026-06-07 incident: auth went bad mid-milestone and the executor
    # refused to commit code based on incomplete reads. Message says
    # exactly what's wrong + exactly what the operator needs to do.
    # No PR was opened; no half-edits landed.
    "auth_degraded":   "GitHub access cut out partway through the work — "
                       "I stopped before pushing anything so the PR "
                       "wouldn't be built on incomplete code. Please ask "
                       "an admin to check the Squad GitHub App "
                       "installation, then send the task again.",
    "auth":            "GitHub authentication kept failing on every repo",
    "repo_missing":    "one or more repos in this task can't be found "
                       "(renamed/deleted/wrong owner?)",
    "clarification_unanswered":
                       "I asked a quick question to get this right and didn't "
                       "hear back, so I couldn't finish it. Please send the task "
                       "again with that detail and I'll take it straight through.",
    "clone":           "I can't clone the repos for this task",
    "build":           "the build keeps failing before any push — looks "
                       "like a build-environment mismatch",
    "workspace_state": "the working copy is in a broken state I can't "
                       "recover from automatically",
    "planner_blocked": "I couldn't find a concrete change to make in the code for this "
                       "part, so I stopped rather than guess — this is a Squad-side problem, "
                       "not your request, and nothing was changed.",
    "manual_step":     "this is a settings change outside the code, not a code change",
    "executor_no_writes": "I read through the code for this part but couldn't "
                       "complete the edits automatically this time — this is a "
                       "Squad-side problem, not your request. Please resend it, ideally as "
                       "a smaller, more specific change (e.g. the single field or "
                       "endpoint to touch), and I'll take it straight through.",
    "clarification_budget_exhausted":
                       "I asked a couple of questions and still couldn't lock "
                       "down one detail without going in circles, so I paused "
                       "this instead of asking again. Please resend it with that "
                       "detail spelled out and I'll take it straight through.",
    # 2026-06-09 — plain-prose copy for each newly-classified internal
    # failure. None of these strings contain file paths, internal
    # symbols, or error codes. Per the analyzer-acceptance-check rule:
    # customer-facing copy is plain prose in the customer's language.
    # The customer's language is detected upstream (spec.user_language)
    # and these blurbs are translated by an upstream layer when needed.
    "analyzer_empty":          "I couldn't pull a clear enough picture from "
                               "the code to land this change automatically. "
                               "Try rephrasing with a bit more detail about "
                               "what specifically should change and I'll retry.",
    "planner_summary_dirty":   "the change was drafted but the write-up came "
                               "back with internal naming that is never shipped to "
                               "you — please send the request again and I'll "
                               "try a different angle.",
    "analyzer_gate_blocked":   "the review I produced wasn't concrete enough "
                               "to act on safely — please re-send the task "
                               "with the specific behavior or page you want "
                               "fixed, and I'll try again.",
    "stalled":                 "this one stalled mid-run inside Squad — "
                               "please send it again.",
}


def reclassify_empty_plan_with_sibling_pr(all_ms_results: list) -> int:
    """A milestone that hard-failed with planner_emitted_empty_plan is a
    legitimate NO-CHANGE — not a failure — when another milestone for the SAME
    project shipped a PR in this spec (the fix landed in the sibling; this
    over-decomposed milestone had nothing left to change). Reclassify such
    milestones in-place (ok=True, no_changes=True, error cleared) so they never
    render as ❌ "didn't land". Returns how many were reclassified. PURE (mutates
    the passed list); never raises (guards non-dict rows)."""
    rows = [r for r in (all_ms_results or []) if isinstance(r, dict)]
    proj_has_pr = {
        (r.get("project_id") or "")
        for r in rows
        if r.get("ok") is not False and (r.get("pr_url") or "").strip()
    }
    # ONLY a TRUE empty plan is a legit no-change. A prose planner BLOCK ("could
    # not confirm which file implements X") is a REAL gap — the 2026-09-16 widening
    # to ANY planner_blocked cause laundered the CoachAI Ask/Explain/Quiz mode-
    # buttons miss into "complete" behind a sibling label PR (founder call
    # 2026-09-28: a half-built piece must stay VISIBLE, not read as done).
    from v2.agents.planning.empty_plan_corrective import is_empty_plan_error  # noqa: PLC0415
    n = 0
    for r in rows:
        if (r.get("ok") is False
                and (r.get("project_id") or "") in proj_has_pr
                and is_empty_plan_error(r.get("error") or "")):
            r["ok"] = True
            r["no_changes"] = True
            r["error"] = ""
            n += 1
    return n


def scrub_error_for_customer(error_text: str) -> str:
    """Map any internal milestone/spec failure string to plain prose
    safe for customer messages.

    Wraps `_classify_failure_cause` + `_CASCADE_CUSTOMER_BLURB`. When
    classification falls through to `unknown`, returns a generic
    "didn't land — please send again" rather than the raw error
    string. The raw string is ALWAYS available to operators via
    `milestones.data.last_error` and the admin panel; it must never
    appear in a WhatsApp/Slack/Telegram bubble per the
    customer-facing-prose rule.

    Pre-2026-06-09 the three customer-message renderers
    (_format_todo_preview_message in this file, _render_failure_singleton
    in spec_pipeline.py) sliced `err[:200]` straight into the message
    and leaked strings like:
      - "customer_summary_engineering_changelog: planner emitted
        forbidden engineering tokens (violations=3): file_path:'docs/...',
        db_table_name:'ACA_DEF_Coaching'..."
      - "planner_emitted_empty_plan: machine_plan has no
        files_to_modify, files_to_create, or files_to_delete..."
      - "Analysis produced no output"
    """
    if _fcopy.enabled():  # honest reason + next step, never "send it again"
        return _fcopy.scrub(error_text)
    if not (error_text or "").strip():
        return "this one didn't land — please send it again."
    cause = _classify_failure_cause(error_text)
    if cause == "planner_blocked" and _manual.error_says_noncode(error_text):
        return _manual.NONCODE_BLURB  # a settings change outside the code — never "resend with one more line"
    blurb = (_manual.customer_text(error_text) if cause == "manual_step" else None) or _CASCADE_CUSTOMER_BLURB.get(cause)
    if blurb:
        return blurb
    # Unknown cause: don't leak the raw string. Generic safe copy.
    return (
        "this one didn't land on Squad's side — please send the task "
        "again, and if it keeps failing rephrase it with a bit "
        "more detail about what should happen."
    )


def _classify_failure_cause(error_text: str) -> str:
    """Map a raw todo error string to a coarse cause key. Returns
    "unknown" when nothing matches; the cascade-abort logic skips
    unknown-cause entries so one-off transients don't trip the
    detector. Case-insensitive substring match."""
    if not error_text:
        return "unknown"
    low = error_text.lower()
    for cause, patterns in _CASCADE_CAUSE_PATTERNS:
        for p in patterns:
            if p in low:
                return cause
    return "unknown"


def _record_redundant_clarification(
    *, spec: dict, session: dict, milestone: dict, question: str,
) -> bool:
    """SISA SAFETY NET (2026-09-11, spec_ad2f27bd).

    A planner clarification is a LEGITIMATE state, so it never writes a
    `failure_cause` event — which is exactly why the ledger was blind when the
    planner asked the customer for the URL the request ALREADY contained
    (`/api/certificates/26228/downloadRequest`, 404). When the question asks for
    a URL/path/endpoint the customer already handed over, emit a squad-owned
    `redundant_clarification` failure_cause so SISA surfaces + ranks it even
    after the unified.py prompt hardening. Returns True when redundant. The
    detector is pure (v2/agents/clarification_guard); this never raises."""
    try:
        from v2.agents.clarification_guard import (  # noqa: PLC0415
            clarification_is_redundant_ask,
        )
        if not clarification_is_redundant_ask(question, spec.get("user_message") or ""):
            return False
        from observability import pipeline_events as _pe_rc  # noqa: PLC0415
        _pe_rc.record(
            kind="failure_cause", ok=False,
            spec_id=spec.get("id", "") or None,
            session_id=session.get("id", "") or None,
            tenant_id=session.get("tenant_id", "") or None,
            stage="planner",
            detail={"cause": "redundant_clarification",
                    "question": str(question)[:200]},
        )
        return True
    except Exception as _rc_err:  # noqa: BLE001
        print(
            f"[pipeline-v2] redundant_clarification check failed "
            f"mid={milestone.get('id', '?')[:12]}: {_rc_err}",
            flush=True,
        )
        return False


async def _apply_answerability_gate(
    *, spec: dict, session: dict, milestone: dict, todo: dict, project: dict,
    wa_send, user_message: str, merged_analysis: bool, attempt_rrp: int,
    plan_result: dict,
) -> dict:
    """HARD answerability gate (2026-09-11, spec_ad2f27bd — "بناء رابع بوابة").

    The planner returned a clarification (`ask_user`). Before Squad parks and
    asks the customer, a STRICT judge decides whether the question is ALREADY
    answered by the request. If it is, this INJECTS the answer and RE-PLANS
    ONCE — turning a needless question into a build ("block means internal
    re-do"). Returns the (possibly re-planned) plan_result.

    Guarantees:
      * BOUNDED — at most one re-plan; if the re-plan still wants to ask, the
        original clarification stands (never loops, never burns unbounded cost).
      * FAIL-SAFE — on any error, a low-confidence verdict, or a genuinely
        unanswerable question, returns plan_result UNCHANGED (the customer still
        gets asked). Building on a guess is never allowed.
      * KILL-SWITCH — answerability-gate (default on); set off to disable.

    A planner that asks a request-answerable question is itself a squad defect,
    so SISA's `redundant_clarification` signal is still stamped even when we
    auto-recover (keeps the class measured, not silently swallowed)."""
    question = str(plan_result.get("ask_user_question") or "").strip()
    if not question:
        return plan_result
    # Kill-switch, mirrors intent-coverage (fleet-wide, env-driven, default on).
    request = spec.get("user_message") or user_message or ""
    mid = milestone.get("id", "?")[:12]
    try:
        from v2.agents.answerability_gate import (  # noqa: PLC0415
            answer_text,
            build_answerability_prompt,
            is_answerable,
        )
        _system, _user = build_answerability_prompt(question, request)
        from claude_runner import _get_litellm_model, model_out_limit  # noqa: PLC0415,E501
        from v2.brain import _llm_structured_call  # noqa: PLC0415
        _m, _ = _get_litellm_model("validation")
        _r = _llm_structured_call(
            system_prompt=_system, user_prompt=_user,
            task_type="validation", max_tokens=model_out_limit(_m),
        )
        _verdict = (_r or {}).get("parsed") or {}
        if not (_r or {}).get("ok") or not is_answerable(_verdict):
            return plan_result  # genuinely ambiguous → let the customer be asked
        _answer = answer_text(_verdict)
    except Exception as _ag_err:  # noqa: BLE001
        print(f"[pipeline-v2] answerability_gate judge errored mid={mid}: "
              f"{_ag_err}", flush=True)
        return plan_result

    # The judge is confident the request already answers this. Keep SISA's
    # squad-defect signal, then re-plan ONCE with the answer injected.
    _record_redundant_clarification(
        spec=spec, session=session, milestone=milestone, question=question)
    try:
        from observability import pipeline_events as _pe_ag  # noqa: PLC0415
        _pe_ag.record(
            kind="answerability_gate", ok=True,
            spec_id=spec.get("id", "") or None,
            session_id=session.get("id", "") or None,
            tenant_id=session.get("tenant_id", "") or None,
            stage="planner",
            detail={"question": question[:200], "answer": _answer[:200]},
        )
    except Exception as _pe_err:  # noqa: BLE001
        _v2_log().debug("answerability_gate event record skipped: %s", _pe_err)
    print(f"[pipeline-v2] answerability_gate: BLOCKED redundant ask, re-planning "
          f"with injected answer mid={mid}", flush=True)
    _regated_um = (
        f"{user_message}\n\n"
        "## The detail you were about to ask the customer for is ALREADY in "
        "their request — do NOT ask for it again.\n"
        f"You wanted to ask: {question}\n"
        f"The answer, taken from their request: {_answer}\n"
        "Use this and produce the concrete plan / build now."
    ).strip()
    try:
        from v2.orchestration import planning_deescalation as _pd_ag  # noqa: PLC0415,E501
        _tok = _pd_ag.set_for_attempt(attempt_rrp, milestone.get("plan") or "")
        try:
            _replanned = await __import__("v2.followup_pr_reads", fromlist=["_"]).scoped(_sp._plan_milestone(  # F2: same-PR follow-up reads the PR head
                session=session, milestone=milestone, todo=todo,
                project=project, wa_send=wa_send,
                user_message=_regated_um, merged_analysis=merged_analysis,
            ), session, [milestone.get("project_id", "") or ""])
        finally:
            _pd_ag.reset(_tok)
    except BaseException as _rp_err:  # noqa: BLE001
        print(f"[pipeline-v2] answerability re-plan crashed mid={mid}: "
              f"{_rp_err!r} — falling back to the original clarification",
              flush=True)
        return plan_result
    # If the re-plan STILL wants to ask, honor it (the question survived a fair
    # second look) — never loop.
    return _replanned if isinstance(_replanned, dict) else plan_result


def _classify_todo_result_cause(todo_result: dict) -> str:
    """Classify the cause from the WHOLE todo result, not just the
    aggregated `error` string.

    ── 2026-05-18 (Phase E: E8) ──
    Pre-fix: cascade-abort called `_classify_failure_cause(todo_result.
    get("error"))`. Plenty of failure shapes leave the top-level
    `error` empty (planner_needs_clarification, no_diff combined with
    ok=False, awaiting_approval mis-set) — the classifier returned
    "unknown", cascade-abort skipped them, the spec burned its retry
    budget on a real root cause. Now: classify on (top-level error +
    every milestone's error/blocked_reason/no_diff_reason/preview_url
    failure tail), picking the most specific match. Falls back to
    "unknown" if nothing matches anywhere.
    """
    if not isinstance(todo_result, dict):
        return "unknown"
    # A todo that actually succeeded is NEVER a failure cause — even if
    # one of its milestones was no_diff (legitimate "no changes needed
    # in this project") with reason text that happens to substring-match
    # a cause pattern. 2026-06-03 incident: the planner's no_diff_reason
    # text was being substring-matched against cause patterns, making
    # a successful todo look like a failure → 3 in a row → cascade-abort
    # cancelled every remaining milestone in the spec.
    if todo_result.get("ok") is True:
        return "unknown"
    # First pass: top-level error (cheapest, most common).
    top_cause = _classify_failure_cause(todo_result.get("error") or "")
    if top_cause != "unknown":
        return top_cause
    # Second pass: scan each milestone's error fields. no_diff_reason is
    # explicitly EXCLUDED — it describes why no edits were needed, not
    # why a milestone failed. Feeding it through the failure classifier
    # was the root of the cascade bug above.
    for m in todo_result.get("milestones") or []:
        if not isinstance(m, dict):
            continue
        # Skip milestones that themselves succeeded (no_diff or PR opened).
        if m.get("ok") is True or m.get("no_diff"):
            continue
        for field in ("error", "blocked_reason"):
            cause = _classify_failure_cause(m.get(field) or "")
            if cause != "unknown":
                return cause
    return "unknown"


# Two patterns: parenthesized "(proj_xxxxxxxxx)" attached to a word,
# and bare " proj_xxxxxxxxx " in-line. Both get replaced with a single
# space; collapsed whitespace afterward removes the seam.
_PROJECT_ID_PAREN_RE = __import__("re").compile(r"\s*\(\s*proj_[0-9a-fA-F]{8,}\s*\)")
_PROJECT_ID_BARE_RE = __import__("re").compile(r"\bproj_[0-9a-fA-F]{8,}\b")


def _strip_internal_ids(text: str) -> str:
    """Strip internal project IDs (proj_xxxxxxxx[xx]) from text bound
    for the customer channel. Customer-visible leak 2026-06-01: spec
    5d8e3eee's todos shipped to Slack as e.g. 'في مشروع Backend V1
    (proj_60bcd6ca3d9f)، إضافة نقاط نهاية...' — the project ID is a
    database key the customer must never see. The spec_gen prompt now
    forbids these in description/title, but this is a defense-in-depth
    scrub at the renderer so any future drift gets cleaned at the
    boundary."""
    if not text:
        return text
    cleaned = _PROJECT_ID_PAREN_RE.sub("", text)
    cleaned = _PROJECT_ID_BARE_RE.sub(" ", cleaned)
    # Collapse double spaces / leading whitespace after the strips.
    cleaned = " ".join(cleaned.split())
    return cleaned


def _short(text: str, n: int) -> str:
    from v2.message_split import truncate_at_boundary  # word-boundary cut, never mid-word
    return truncate_at_boundary(_strip_internal_ids((text or "").strip()), n)


async def _safe_send(
    wa_send: Callable, phone: str, text: str, channel: str, chat_id: str,
):
    """Best-effort send — never raises out of a pipeline step. Returns
    the channel handle of the FIRST chunk (Slack ts / WA wamid / Telegram
    message_id) so callers that want to react can do so. None on failure.
    An empty text is nothing to say (e.g. a parked step) — never sent."""
    if not (text or "").strip():
        return None
    try:
        return await wa_send(phone, text, channel, chat_id)
    except Exception as e:
        print(f"[pipeline-v2] wa_send failed: {e}", flush=True)
        return None


# Per-todo announcement / reaction wiring lives in v2/orchestration/todo_announce.py


# ═════════════════════════════════════════════════════════════════════
# L-heavy helpers (founder rule 2026-05-10) —


def _resolve_spec_id_for_pool(session: dict, pr_meta: dict | None = None) -> str:
    """Resolve the canonical spec_id used for workspace_pool paths.

    All L-heavy code MUST go through this helper. The bug it fixes
    (2026-05-10, found minutes after first canary): different code
    paths resolved spec_id with different fallbacks. Some fell to
    `session_id` (a UUID like `980e35e6-...`); others used the real
    `spec_id` (like `spec_50ae980a5612413d`). The workspace was
    created at one path and cleaned up / reset at another — every
    `last_good_sha` write was lost, every retry re-cloned from
    origin and discarded prior todos' work.

    Resolution order (each step is the canonical source if present):
      1. session.data["todo_pipeline_v2"]["spec_id"]   ← set at v2 init
      2. session.data["spec_id"]                        ← legacy callers
      3. pr_meta["spec_id"]                             ← per-todo metadata
      4. EMPTY STRING                                    ← bail; caller should
                                                          NOT engage L-heavy
                                                          rather than fall to
                                                          session_id (the bug)

    Returns "" when no spec_id is available — callers MUST treat this
    as "do not use the workspace pool" rather than substituting any
    other identifier.
    """
    data = session.get("data") or {}
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except Exception:
            data = {}
    v2_blob = data.get("todo_pipeline_v2") or {}
    spec_id = (
        v2_blob.get("spec_id")
        or data.get("spec_id")
        or ((pr_meta or {}).get("spec_id"))
        or ""
    )
    return str(spec_id or "").strip()


async def _lheavy_run_preflight(
    *,
    spec_id: str,
    project_id: str,
    project: dict,
    branch: str = "",
) -> tuple[bool, str]:
    """Option G (founder rule 2026-05-10): one preflight build per project
    at spec finalize, on the accumulated persistent-workspace branch.

    Per-todo preflight is skipped (saves ~7min × N todos for an Angular
    project). The accumulated build here covers all of this spec's todos
    for `project_id` in one go.

    Returns (ok, error_message). On failure: caller skips push + PR-open.
    Preflight self-heals up to 3 iterations internally (its existing
    behavior); any commits it adds during self-heal land on the same
    workspace branch and ship in the same PR.

    `branch` lets a missing local workspace be rebuilt from the remote
    branch (every completed todo pushes there) — so a container
    restart or a cleanup race can no longer strand a finalized spec.
    """
    ws_path = _ws_pool.workspace_path(spec_id, project_id)
    if not _ws_pool.has_existing_checkout(ws_path):
        # Local workspace is gone. Every completed todo pushed its
        # commits to the remote branch — rebuild from there so no work
        # is lost. (Pre-fix this returned a hard "no .git" failure and
        # the customer's finished work was stranded.)
        recovered = await _lheavy_ensure_workspace(
            spec_id=spec_id, project_id=project_id,
            project=project, branch=branch,
        )
        if not recovered:
            return False, (
                "workspace could not be recovered from the remote branch"
                if branch else
                "workspace has no .git (no commits to verify)"
            )

    try:
        from agent.ci.preflight import run_preflight  # noqa: PLC0415
    except ImportError as _imp_err:
        return False, f"preflight module unavailable: {_imp_err}"

    async def _noop_status(_msg: str) -> None:
        # Silent at finalize — the customer-facing message is the final
        # PR or failure summary, not per-iteration preflight chatter.
        return None

    # B3 (2026-05-12): book builder wall-clock to costs so spec finalize
    # is visible in /api/admin/specs/{id}/cost. Without this, build time
    # is invisible to the founder/admin — cost dashboards undercount by
    # the full preflight duration (often the biggest single charge).
    import time as _t
    _pf_start = _t.perf_counter()
    try:
        _pf = await run_preflight(
            cwd=ws_path,
            project=project,
            project_id=project_id,
            original_task="L-heavy spec-finalize build (accumulated todos)",
            on_status=_noop_status,
            max_iterations=3,
            spec_id=spec_id,
            tenant_id=project.get("tenant_id", "") or "",
            base_branch=_base_branch_of(project, project_id),   # fix #8a: CI that skips this base ≠ CI
        )
    except Exception as _pf_err:
        _pf_elapsed = _t.perf_counter() - _pf_start
        try:
            from cost.meter import charge as _charge
            _charge(
                spec_id=spec_id, project_id=project_id,
                tenant_id=project.get("tenant_id", "") or "",
                kind="build_minutes", build_seconds=_pf_elapsed,
                metadata={
                    "stage": "build", "phase": "lheavy_finalize",
                    "outcome": "crashed",
                    "error": f"{type(_pf_err).__name__}: {str(_pf_err)[:200]}",
                },
            )
        except Exception:
            pass
        return False, f"preflight crashed: {type(_pf_err).__name__}: {_pf_err}"

    _pf_elapsed = _t.perf_counter() - _pf_start
    _pf_green = bool(getattr(_pf, "green", False))
    _pf_skipped = bool(getattr(_pf, "skipped", False))
    _pf_setup_fail = bool(getattr(_pf, "setup_failure", False))
    _outcome = (   # a skipped build (no build command found) is NOT green evidence
        "skipped" if _pf_skipped
        else ("green" if _pf_green
              else ("setup_failure" if _pf_setup_fail else "red"))
    )
    _outcome = "oom" if _pf_setup_fail and getattr(_pf, "missing_tool", "") == "memory" else _outcome  # fix #8b
    from integrations import build_offload as _bo  # noqa: PLC0415 — OOM → external build server (card line)
    _sgate.record_build(spec_id, project_id, _outcome, pf=_pf,  # success gate: sandbox build+tests = evidence
                        offload=_bo.pop_note(ws_path))
    # A+++ 2.2 (evidence-cited PRs): stash verdict + duration + log tail
    # so the PR body can cite its build receipt (flag `pr_evidence`,
    # default OFF). All logic lives in pr_lifecycle/evidence.py; fail-open.
    try:
        from pr_lifecycle.evidence import record_preflight as _ev_record  # noqa: PLC0415
        _ev_record(
            spec_id=spec_id, project_id=project_id,
            tenant_id=project.get("tenant_id", "") or "",
            verdict=_outcome, duration_s=_pf_elapsed,
            iterations=int(getattr(_pf, "iterations", 0) or 0),
            log_tail=str(getattr(_pf, "last_error", "") or ""),
            workspace_path=ws_path,
            default_branch=_base_branch_of(project, project_id),
        )
    except Exception as _ev_err:  # noqa: BLE001
        _v2_log().warning("pr_evidence_record_failed", error=str(_ev_err)[:200])
    try:
        from cost.meter import charge as _charge
        _charge(
            spec_id=spec_id, project_id=project_id,
            tenant_id=project.get("tenant_id", "") or "",
            kind="build_minutes", build_seconds=_pf_elapsed,
            metadata={
                "stage": "build", "phase": "lheavy_finalize",
                "outcome": _outcome,
                "iterations": int(getattr(_pf, "iterations", 0) or 0),
            },
        )
    except Exception as _meter_err:
        print(f"[lheavy preflight] cost.meter failed (non-fatal): {_meter_err}", flush=True)

    if _outcome == "oom":   # fix #8b: not a code error — push, open the DRAFT PR; the gate holds it (build_oom)
        return True, ""
    if _pf_setup_fail:
        from integrations.builder_client import setup_failure_text as _sft  # customer-readable (W1)
        return False, f"preflight_setup_failure: {_sft(getattr(_pf, 'missing_tool', '<unknown>'))}"
    if not _pf_green and not _pf_skipped:
        raw_err = getattr(_pf, "last_error", "") or ""
        # 2026-05-19: surface the actual CodeBuild error to the customer
        # instead of a 300-char single-line truncation. When
        # build-log-summary is on, we extract distilled error lines +
        # attribution (customer_code / customer_deps / squadcode_infra)
        # and prefix the message with `customer_owned:` / `infra_owned:`
        # so the summary renderer can frame it correctly. When the flag
        # is off, fall back to the legacy single-line truncation.
        try:
            from integrations import build_log_summary as _bls
            # 2026-05-23 (Acme S-7M6XVD fix): pass the spec's
            # touched files so customer_code attribution can be
            # upgraded to squadcode_code when the failing file is
            # one the executor JUST wrote to. Default branch comes
            # from project settings; fall back to "main".
            _touched: list[str] = []
            try:
                _default_branch = _base_branch_of(project, project_id)
                _res = _scrubbed_run(
                    ["git", "-C", ws_path, "diff", "--name-only",
                     f"origin/{_default_branch}...HEAD"],
                    capture_output=True, text=True, timeout=10,
                )
                if _res.returncode == 0 and _res.stdout:
                    _touched = [
                        ln.strip() for ln in _res.stdout.splitlines()
                        if ln.strip()
                    ]
            except Exception as _gdf_err:  # noqa: BLE001
                # git diff is best-effort. A failure here means the
                # classifier loses its diff signal and the message
                # falls back to the (less accurate) pattern-only
                # behavior — still better than crashing the summary.
                print(
                    f"[lheavy preflight] git diff for touched_files "
                    f"failed (non-fatal): {_gdf_err}", flush=True,
                )
            _s = _bls.summarize_build_log(
                raw_err, touched_files=_touched or None,
            )
            # Serialize the structured summary into the error string
            # so the renderer can reconstruct it. The leading tag
            # tells the renderer this is a structured payload.
            import json as _json
            payload = _json.dumps({
                "attribution": _s.attribution,
                "framing": _s.framing,
                "action": _s.action,
                "error_lines": _s.error_lines,
                "raw_excerpt": _s.raw_excerpt,
                "matched_pattern": _s.matched_pattern,
            })
            return False, f"preflight_red_v2:{payload}"
        except Exception as _bls_err:  # noqa: BLE001
            print(f"[lheavy preflight] log summary failed (non-fatal): {_bls_err}", flush=True)
        last_err = raw_err[:300].replace("\n", " ")
        return False, f"preflight_red: {last_err}"

    print(
        f"[lheavy preflight] ok spec={spec_id[:14]} project={project_id[:14]} "
        f"(green={_pf_green} skipped={_pf_skipped} elapsed={_pf_elapsed:.1f}s)",
        flush=True,
    )
    if _pf_green:   # the self-heal's edits ship — the pushed branch is the code that was built
        await __import__("v2.base_break", fromlist=["_"]).routed(ws_path, project, project_id, spec_id)  # self_heal_commit
    return True, ""


async def _resolve_repo_full_and_token(
    project: dict, project_id: str = "",
) -> tuple[str, str]:
    """Resolve (repo_full, github_token) for an L-heavy git operation —
    per-todo push, finalize push, or workspace re-clone.

    Raises `AppTokenUnavailable` when a tenant is set but its GitHub App
    token can't be resolved, so the caller retries cleanly instead of
    acting under the operator PAT (Phase E:E1 invariant). Raises
    `ValueError` when repo_full or a token genuinely can't be resolved.
    """
    _raw_repo = ""
    repos = project.get("repos") or {}
    if repos:
        _raw_repo = next(iter(repos.values())) or ""
    if isinstance(_raw_repo, dict):
        _raw_repo = _raw_repo.get("url", "") or ""
    repo_full = str(_raw_repo).strip()
    if repo_full.startswith("git@github.com:"):
        repo_full = repo_full[len("git@github.com:"):]
    elif "github.com/" in repo_full:
        repo_full = repo_full.split("github.com/", 1)[1]
    if repo_full.endswith(".git"):
        repo_full = repo_full[:-4]
    repo_full = repo_full.strip("/")
    if not repo_full:
        raise ValueError("could not resolve repo_full from project")

    github_token = ""
    tenant_id = project.get("tenant_id", "") or ""
    if tenant_id:
        try:
            from api.github_app import get_token_for_tenant  # noqa: PLC0415
            github_token = await get_token_for_tenant(tenant_id, repo_full) or ""
        except Exception as _gt_err:
            print(f"[lheavy git] GitHub App token failed: {_gt_err}", flush=True)
        if not github_token:
            try:
                from workspace.local_repo import AppTokenUnavailable  # noqa: PLC0415
            except Exception:
                AppTokenUnavailable = RuntimeError  # type: ignore[misc, assignment]
            raise AppTokenUnavailable(
                project_id=project_id,
                repo_alias=repo_full or "<unknown>",
                tenant_id=tenant_id,
            )
    if not github_token:
        github_token = os.getenv("GITHUB_TOKEN", "") or ""  # empty-tenant fallback: operator PAT
    if not github_token:
        raise ValueError("no GitHub token available")
    return repo_full, github_token


async def _lheavy_ensure_workspace(
    *,
    spec_id: str,
    project_id: str,
    project: dict,
    branch: str,
    force: bool = False,
) -> bool:
    """Guarantee the (spec, project) workspace is a real git checkout of
    `branch` — rebuilding it from the remote branch when it is missing.

    The remote branch is the durable source of truth: every todo pushes
    its commits there as it completes. So a lost workspace (container
    restart, a retry-reset nuke, a `cleanup_workspace` that left a
    root-owned `node_modules` husk) is fully recoverable here — no
    committed work is lost. Returns True when the workspace ends up a
    checkout of `branch`.

    `force=True` rebuilds from the remote even when a local checkout
    already exists — used by the retry-reset to drop a failed attempt's
    local commits while keeping every earlier todo's pushed work.
    """
    ws_path = _ws_pool.workspace_path(spec_id, project_id)
    if _ws_pool.has_existing_checkout(ws_path) and not force:
        return True
    if not (branch or "").strip():
        return False
    try:
        repo_full, token = await _resolve_repo_full_and_token(project, project_id)
    except ValueError as _ve:
        print(f"[lheavy ensure-ws] cannot resolve repo/token: {_ve}", flush=True)
        return False
    authed_url = __import__("githost").auth_clone_url(repo_full, token)
    # OFFLOAD: reclone_from_remote runs blocking git init/remote/fetch/checkout
    # (subprocess.run) — a full frontend-repo fetch can take tens of seconds. On
    # the async event loop that STARVES the heartbeat → the watchdog reaps the
    # spec mid-run (the #487 freeze class, hit on the retry/recovery re-clone path
    # where existing_checkout is False). Run it off the loop.
    ok = await asyncio.to_thread(_ws_pool.reclone_from_remote, ws_path, authed_url, branch)
    print(
        f"[lheavy ensure-ws] {'recovered' if ok else 'FAILED to recover'} "
        f"workspace from remote spec={spec_id[:14]} project={project_id[:14]} "
        f"branch={branch}",
        flush=True,
    )
    return ok


async def _lheavy_push_branch(
    *,
    spec_id: str,
    project_id: str,
    project: dict,
    branch: str,
    expected_commit_sha: str = "",
) -> tuple[bool, str]:
    """L-heavy finalize: push the locally-accumulated branch to GitHub.

    Called once per (spec, project) at spec finalize, BEFORE
    `_open_pr_after_final_approval`. Returns (ok, error_message).

    EVERY return path logs (success AND failure) — pre-2026-05-16 only
    the success path printed, so silent push failures (the one that
    stranded spec_0a6b1bd1e6434de2's 4 milestones with 0 PRs) left no
    trace in eb-stdouterr.log. Failure messages now include the reason
    string so log-grep can spot them.

    ── 2026-06-03 cross-host recovery ──
    Before this fix, the "workspace has no .git on this host" path
    failed even when the per-todo push (which fires on the executor's
    host immediately after each todo) had ALREADY made the work durable
    on GitHub. We now short-circuit: when the local workspace is gone
    but the remote branch exists at the expected commit, treat the
    push as already-done. Pre-fix, spec_3b5663a588fe4eee's Backend v1
    todo lost the entire PR because of this exact mismatch — the
    commit was on GitHub but finalize landed on the wrong host.
    """

    def _fail(reason: str) -> tuple[bool, str]:
        print(
            f"[lheavy push] FAILED spec={spec_id[:14]} project={project_id[:14]} "
            f"branch={branch}: {reason}",
            flush=True,
        )
        return False, reason

    if not (branch or "").strip():
        return _fail("no branch to push")

    ws_path = _ws_pool.workspace_path(spec_id, project_id)
    if not _ws_pool.has_existing_checkout(ws_path):
        # ── 2026-06-03 ROOT FIX: remote IS the source of truth ──
        # Per-host local workspaces are a CACHE, not the durable store.
        # When finalize lands on a different EB host than the executor
        # (load balancer round-robin / least-conn picks freely), the
        # local cache is empty. Every completed todo's per-todo push
        # (line ~3276) made the work durable on the remote branch, so
        # we rebuild the cache from there and continue normally.
        #
        # This mirrors what `_lheavy_run_preflight` already does for
        # the build step — that path has been cross-host safe since
        # 2026-05-23. Finalize-push was the only remaining function
        # that gave up instead of reclone'ing, which is why
        # spec_3b5663a588fe4eee lost its PR today.
        print(
            f"[lheavy push] workspace missing locally — reclone from remote "
            f"branch={branch} spec={spec_id[:14]} project={project_id[:14]}",
            flush=True,
        )
        recovered = await _lheavy_ensure_workspace(
            spec_id=spec_id, project_id=project_id,
            project=project, branch=branch,
        )
        if recovered:
            # ws_path is now a real checkout of `branch`. Fall through
            # to the normal push path — it will be a no-op fast-forward
            # because the local commits we just fetched ARE the remote.
            print(
                "[lheavy push] workspace recovered from remote — proceeding "
                "to push (will be a no-op fast-forward).",
                flush=True,
            )
        else:
            # Reclone itself failed. Three sub-cases:
            #   (a) Remote branch absent → per-todo push never reached
            #       GitHub, work is truly lost. Fail honestly.
            #   (b) Remote branch exists at expected commit → reclone
            #       hit a transient (disk, network) but the work IS
            #       durable. No-op the push; PR-open can run against
            #       the remote directly.
            #   (c) Remote branch exists at a DIFFERENT commit → state
            #       has diverged; operator must reconcile.
            try:
                _repo_full, _gh_token = await _resolve_repo_full_and_token(
                    project, project_id,
                )
                _authed_url = __import__("githost").auth_clone_url(_repo_full, _gh_token)
                _remote_sha = _ws_pool.remote_branch_head_sha(_authed_url, branch)
            except Exception as _probe_err:
                _remote_sha = ""
                print(
                    f"[lheavy push] reclone failed AND remote probe failed — "
                    f"falling through to fail-fast: {_probe_err}",
                    flush=True,
                )
            if _remote_sha and (
                not expected_commit_sha or _remote_sha == expected_commit_sha
            ):
                print(
                    f"[lheavy push] reclone failed but remote already at "
                    f"{_remote_sha[:10]} (work is durable). Skipping push; "
                    f"PR-open will reference the remote branch directly.",
                    flush=True,
                )
                return True, ""
            if _remote_sha and expected_commit_sha and _remote_sha != expected_commit_sha:
                return _fail(
                    f"could not reclone workspace AND remote branch is at "
                    f"{_remote_sha[:10]} while expected was "
                    f"{expected_commit_sha[:10]}. Diverged state — operator "
                    f"must reconcile manually."
                )
            return _fail(
                f"could not reclone workspace from remote — branch "
                f"{branch} does not exist on the remote (per-todo push "
                f"never reached GitHub). Local commits on the executor's "
                f"host are unrecoverable from this finalize host."
            )

    # Resolve repo_full + GitHub token. `_resolve_repo_full_and_token`
    # raises AppTokenUnavailable when a tenant is set but its App token
    # can't be resolved — that propagates so the finalize retries
    # cleanly rather than pushing under the operator PAT (Phase E:E1).
    try:
        repo_full, github_token = await _resolve_repo_full_and_token(
            project, project_id,
        )
    except ValueError as _ve:
        return _fail(str(_ve))

    # W1: push via a per-call credential helper (hooks off) — the token never
    # enters .git/config; origin stays clean (scrub kept as belt+braces).
    _git_auth = git_auth_env(github_token)  # W1: token only in the push/fetch env
    _clean_url = __import__("githost").auth_clone_url(repo_full)  # GitHub https URL / local bare repo (token-free)

    def _scrub_origin() -> None:
        try:
            _scrubbed_run(
                ["git", "remote", "set-url", "origin", _clean_url],
                cwd=ws_path, capture_output=True, timeout=60,
            )
        except Exception:
            pass  # best-effort; never mask the push result

    try:
        _scrubbed_run(
            ["git", "remote", "set-url", "origin", _clean_url],
            cwd=ws_path, capture_output=True, timeout=60,
        )
    except Exception as _ru_err:
        _scrub_origin()
        return _fail(f"remote set-url failed: {_ru_err}")

    from job_queue import push_lock as _push_lock  # noqa: PLC0415 — week-3 item 8
    try:  # off-loop push under a renewed lock, timeout < TTLs
        push_r = await _push_lock.push_branch(
            _scrubbed_run, ws_path=ws_path, branch=branch,
            repo_full=repo_full, env=_git_auth,
        )
    except Exception as _p_err:
        _scrub_origin()
        return _fail(f"push exception: {_p_err}")
    finally:
        _scrub_origin()

    if push_r.returncode != 0:
        full_err = push_r.stderr.decode(errors="replace") if push_r.stderr else ""
        err = full_err[:300]

        # ── 2026-10-04 non-fast-forward recovery (SISA / finalize) ──
        # `_lheavy_push_branch` is BOTH the per-todo push and the finalize
        # push, and the SAME remote branch is pushed repeatedly — sometimes
        # from DIFFERENT EB hosts (the load balancer round-robins). A host
        # whose local checkout is STALE (workspace_pool reuses an existing
        # checkout WITHOUT fetching) pushes a branch the remote is already
        # AHEAD of → GitHub rejects it "non-fast-forward" even though the
        # work is fully durable on the remote (an earlier / sibling push
        # from another host already carried a SUPERSET). Pre-fix this was
        # terminal → the milestone died → the whole spec was downgraded to a
        # false `partial_success` (prod spec_df11857563a44903, b2bService,
        # 2026-10-04). This completes the OTHER half of the 2026-06-03
        # cross-host recovery (which handled a MISSING checkout, not a STALE
        # one) with the SAME remote-is-source-of-truth principle as the
        # durable-success path above (~1528): PROVEN remote containment ⇒
        # no-op success. NON-DESTRUCTIVE — fetch + ancestry reads only,
        # NEVER a force-push; a genuinely diverged branch fails honestly.
        _nonff_markers = (
            "non-fast-forward", "fetch first", "updates were rejected",
            "[rejected]", "tip of your current branch is behind",
        )
        if any(m in full_err.lower() for m in _nonff_markers):
            _remote_ref = f"refs/remotes/origin/{branch}"
            # Fetch with the per-call auth env (origin stays clean); scrub
            # again after as belt+braces. OFFLOADED to a
            # thread — a cold single-branch fetch blocks for seconds and must
            # never starve the finalize heartbeat (the #487 freeze class).
            try:
                await asyncio.to_thread(
                    _scrubbed_run,
                    ["git", "remote", "set-url", "origin", _clean_url],
                    cwd=ws_path, capture_output=True, timeout=60,
                )
                _fetch_r = await asyncio.to_thread(
                    _scrubbed_run,
                    ["git", "fetch", "origin",
                     f"+refs/heads/{branch}:{_remote_ref}"],
                    cwd=ws_path, capture_output=True, timeout=120, env=_git_auth,
                )
            finally:
                _scrub_origin()

            if _fetch_r.returncode != 0:
                _ferr = (_fetch_r.stderr.decode(errors="replace")[:200]
                         if _fetch_r.stderr else "")
                return _fail(
                    f"push rejected non-fast-forward and the recovery fetch "
                    f"of {branch} failed ({_ferr}) — cannot verify remote "
                    f"state; not force-pushing."
                )

            # The ref actually pushed is refs/heads/<branch>, NOT HEAD — a
            # recovery checkout can leave HEAD detached on an old base while
            # the branch ref holds the real commits.
            _rp = await asyncio.to_thread(
                _scrubbed_run,
                ["git", "rev-parse", "--verify", "--quiet",
                 f"refs/heads/{branch}"],
                cwd=ws_path, capture_output=True, timeout=60,
            )
            _pushed_sha = (_rp.stdout.decode().strip()
                           if _rp.returncode == 0 and _rp.stdout else "")
            if not _pushed_sha:
                return _fail(
                    f"push rejected non-fast-forward and local ref "
                    f"refs/heads/{branch} does not resolve — cannot verify "
                    f"the work reached the remote; not force-pushing."
                )

            async def _remote_contains(sha: str) -> bool:
                r = await asyncio.to_thread(
                    _scrubbed_run,
                    ["git", "merge-base", "--is-ancestor", sha, _remote_ref],
                    cwd=ws_path, capture_output=True, timeout=60,
                )
                return r.returncode == 0

            # Remote-containment proof. The remote must contain BOTH the local
            # branch tip AND (finalize caller) the executor-recorded commit the
            # milestone is credited with — strictly no weaker than the
            # expected-sha check on the durable-success path above. An
            # `expected_commit_sha` absent from the fetched history makes
            # merge-base error (non-zero) ⇒ not-contained ⇒ honest fail.
            _durable = await _remote_contains(_pushed_sha)
            _exp = (expected_commit_sha or "").strip()
            if _durable and _exp:
                _durable = await _remote_contains(_exp)
            if _durable:
                print(
                    f"[lheavy push] non-fast-forward but the remote already "
                    f"CONTAINS this work (local tip {_pushed_sha[:10]}"
                    + (f" + expected {_exp[:10]}" if _exp else "")
                    + f") — work is durable, treating the push as a no-op. "
                    f"NOTE: the shipped remote tip was NOT preflighted on this "
                    f"host this run. spec={spec_id[:14]} branch={branch}",
                    flush=True,
                )
                return True, ""

            return _fail(
                f"push rejected non-fast-forward and remote branch {branch} "
                f"has DIVERGED — it holds commits this checkout does not, and "
                f"the local/expected work is not contained in it. Refusing to "
                f"force-push; operator must reconcile."
            )

        return _fail(f"push exited {push_r.returncode}: {err}")

    print(
        f"[lheavy push] ok spec={spec_id[:14]} project={project_id[:14]} "
        f"branch={branch}",
        flush=True,
    )
    return True, ""


# ═════════════════════════════════════════════════════════════════════
# Top-level entry — called from spec_orchestrator/spec_pipeline.on_spec_approved
# ═════════════════════════════════════════════════════════════════════


async def run_per_todo_pipeline_serial_v2(
    *,
    session: dict,
    spec: dict,
    approved_todos: list[dict],
    wa_send: Callable,
) -> None:
    """Top-level entry. Drives the todo queue serially.

    Initializes the v2 data shape, sends the intro message, then kicks
    off todo 0. Subsequent todos are driven by `on_preview_reply_v2`
    when the user approves the preview from each todo.
    """
    sid = session["id"]
    phone = session["phone"]
    channel = session.get("channel", "web") or "web"
    chat_id = session.get("chat_id", phone) or phone
    from job_queue import durable_hooks as _dqh  # noqa: PLC0415
    if _dqh.route_pipeline(session, spec, approved_todos):  # week-3: shadow record /
        return  # phase 2 (durable-queue on): enqueued — the WORKER runs it

    if not approved_todos:
        await _safe_send(
            wa_send, phone,
            "No todos to execute. Send a fresh task when you're ready.",
            channel, chat_id,
        )
        from . import session_manager  # noqa: PLC0415
        session_manager.update(sid, state=_sp.STATE_FAILED)
        return

    # ── Phase 4 v1: DAG observation (no execution change yet) ───────
    # Compute the dependency DAG from the spec_gen Phase 3 metadata
    # (`depends_on_todos` + `touches_files_glob`) and LOG it. Persist
    # to session.data so admin views can render it and Phase 4 v2 can
    # consume it as the layer plan.
    #
    # Phase 4 v2 (the parallel layer driver below) consumes `_dag_payload`
    # directly — initialized empty so it's always defined even if the
    # DAG build raises.
    _dag_payload: dict = {}
    try:
        from v2.dag_builder import compute_layers, summarize_layers

        # ── Phase 2 contract-aware DAG (2026-06-04) ─────────────────
        # Pull contracts + explicit deps + the inferred-fallback flag
        # from the spec so the DAG builder can add hard edges for
        # cross-todo dependencies the file-overlap heuristic alone
        # can't see. `dag` / `contracts_inferred` are NOT specs columns —
        # persist_ids reads them row-first, then `spec["analysis"]` where
        # the orchestrator persisted them (2026-09-06 audit: the old
        # `.get("dag")` on the DB row was always None, so a degraded
        # multi-project spec ran cross-project todos in parallel).
        _spec_contracts, _spec_dag_deps, _contracts_inferred = _dag_inputs(spec)
        # Contract-state-aware ordering (2026-07-22): drop producer→consumer
        # ordering for LOCKED contracts so cross-repo parties build in
        # parallel (route_lock binds each party to the contract, STEP C
        # verifies convergence). Kill-switch `contract_dag_parallel`.
        _parallelize_locked = True
        try:
            from flags import is_on as _flag_on  # noqa: PLC0415
            _parallelize_locked = _flag_on(
                "contract_dag_parallel", tenant_id=None, default=True)
        except Exception:
            _parallelize_locked = True
        _dag = compute_layers(
            approved_todos,
            use_file_overlap=True,
            contracts=_spec_contracts,
            explicit_deps=_spec_dag_deps,
            contracts_inferred=_contracts_inferred,
            parallelize_locked=_parallelize_locked,
        )
        print(
            f"[pipeline-v2] {summarize_layers(_dag)} sid={sid[:12]}",
            flush=True,
        )
        if _dag.warnings:
            print(
                f"[pipeline-v2] DAG warnings ({len(_dag.warnings)}): "
                + "; ".join(_dag.warnings[:3]),
                flush=True,
            )
        # Persist to session.data so admin views + Phase 4 v2 can read it.
        # Serialize layers as [[node_ids], [node_ids], ...] — node_id is
        # the index into approved_todos, so a follow-up read is trivial.
        _dag_payload = {
            "ok": _dag.ok,
            "errors": _dag.errors,
            "warnings": _dag.warnings,
            "total_todos": _dag.total_todos,
            "max_parallelism": _dag.max_parallelism,
            "critical_path_length": _dag.critical_path_length,
            "layers": [list(L.node_ids) for L in _dag.layers],
            "edges": {str(k): sorted(v) for k, v in _dag.edges.items()},
        }
        _v2_for_dag = _v2_data_from_session(session) or {}
        _v2_for_dag["dag"] = _dag_payload
        _v2_persist(sid, _v2_for_dag, session=session)
    except Exception as _dag_err:
        # Never let DAG observation break the pipeline.
        print(
            f"[pipeline-v2] DAG observation failed (non-blocking): "
            f"{type(_dag_err).__name__}: {_dag_err}",
            flush=True,
        )

    # Manual (non-code) steps never execute; all-manual → instructions + honest close.
    _manual_ctx = await _manual.prepare_execution(session=session, spec=spec, todos=approved_todos, wa_send=wa_send)
    if _manual_ctx.get("closed"):
        return
    # ── 2026-05-16 incident fix: pre-flight infrastructure check ────
    # Before spending a single Bedrock token, verify the boring
    # infrastructure is actually ready:
    #   - GitHub auth resolves for the tenant
    #   - Every repo on every edit_project_ids is reachable
    # If any fail, surface ONE clear blocker and abort the spec. No
    # analyzer + planner + executor rounds wasted on a doomed run.
    # The customer's 2026-05-16 10-todo SCORM task burned ~$7 over 4
    # hours producing 0 PRs because none of these checks ran.
    # `SQ_PREFLIGHT_DISABLED=true` skips the check — used by tests
    # with fake repos that can't actually be cloned, and as an
    # emergency operator hatch if the check itself misbehaves.
    if (os.getenv("SQ_PREFLIGHT_DISABLED") or "").lower() in {"1", "true", "yes"}:
        print(
            f"[pipeline-v2] preflight DISABLED via env (sid={sid[:12]})",
            flush=True,
        )
    else:
        try:
            from v2.preflight_spec import run_preflight  # noqa: PLC0415

            from . import session_manager  # noqa: PLC0415
            _projects = _sp._load_projects_json("projects") or {}
            _preflight = await run_preflight(
                spec=spec,
                approved_todos=approved_todos,
                projects=_projects,
                tenant_id=session.get("tenant_id", "") or "",
            )
            print(
                f"[pipeline-v2] preflight sid={sid[:12]} "
                f"ok={_preflight.ok} repos={_preflight.repos_checked} "
                f"projects={_preflight.projects_checked} "
                f"duration_ms={_preflight.duration_ms} "
                f"failures={len(_preflight.failures)}",
                flush=True,
            )
            if not _preflight.ok:
                await _safe_send(
                    wa_send, phone,
                    _preflight.customer_message(total_todos=len(approved_todos)),
                    channel, chat_id,
                )
                session_manager.update(sid, state=_sp.STATE_FAILED)
                # Cascade to milestone rows too (this far they don't exist
                # yet — we abort before _ensure_milestone — but call the
                # cascade for symmetry with the post-todo abort path).
                try:
                    from v2.cancellation import (  # noqa: PLC0415
                        cascade_cancel_to_milestones as _cancel_cascade,
                    )
                    _cancel_cascade(
                        spec.get("id", ""),
                        reason="preflight_failed",
                    )
                except Exception:
                    pass
                try:
                    from v2.spec import update_spec  # noqa: PLC0415
                    update_spec(spec.get("id", ""), state="failed")
                except Exception:
                    pass
                return
        except Exception as _pre_err:
            # The pre-flight check itself crashed — DON'T block the spec
            # for that. Log + proceed with the legacy path. Better to
            # risk the cascade than to refuse a healthy task because the
            # preflight module had a bug.
            print(
                f"[pipeline-v2] preflight crashed (proceeding without it): "
                f"{type(_pre_err).__name__}: {_pre_err}",
                flush=True,
            )

    todo_ids = [t["id"] for t in approved_todos]
    total = len(todo_ids)

    # Ensure a milestone per (todo, project) up front: milestone rows don't
    # exist at spec approval (the legacy pipeline makes them in the plans
    # batch), and the v2 chain lists them. 2026-05-06: without this every todo
    # read "no executable milestones" → "0 PR(s) opened" instantly.
    tenant_id = session.get("tenant_id", "") or ""
    workspace_id = session.get("workspace_id", "") or ""
    for t_dict in approved_todos:
        for pid in (t_dict.get("project_ids") or []):
            if not pid:
                continue
            try:
                _sp._ensure_milestone(
                    todo=t_dict, project_id=pid,
                    tenant_id=tenant_id, workspace_id=workspace_id,
                    session_id=sid, phone=phone,
                )
            except Exception as _em_err:
                print(
                    f"[pipeline-v2] _ensure_milestone failed for todo="
                    f"{t_dict.get('id', '?')[:12]} project={pid[:16]}: {_em_err}",
                    flush=True,
                )

    # Precompute last_touch_per_project: for each project ID, the
    # highest todo index that has a milestone in that project. This
    # decides which milestone-execution call gets `is_last=True`
    # (which in turn decides whether `run_claude_code` opens the PR).
    # The PR for project P opens at the LAST todo that touches P,
    # not necessarily the last todo overall.
    from v2.spec import list_milestones_for_todo  # noqa: PLC0415
    last_touch: dict[str, int] = {}
    for ti, t_id in enumerate(todo_ids):
        for m in list_milestones_for_todo(t_id) or []:
            pid = m.get("project_id", "")
            if pid and (m.get("status") or "") != "skipped":  # skipped = manual step, never runs
                last_touch[pid] = ti

    # Initialize v2 state. branches_per_project + last_touch_per_project
    # are LISTS not dicts — see _v2_persist docstring on deep-merge.
    v2 = {
        "version":                "v2",
        "spec_id":                spec.get("id", ""),
        "todo_ids":               todo_ids,
        "todo_idx":               0,
        "total":                  total,
        "branches_per_project":   __import__("v2.followup_pr_reads", fromlist=["_"]).seed_pairs(session, [], list(last_touch)),  # F2: same-PR follow-up → its open PR branch ([] otherwise)
        "last_touch_per_project": _dict_to_pairs(last_touch),
        "completed_todos":        [],
        "parked_at":              0.0,
        "failure_pending":        False,
        "failure_retry_idx":      None,
        "manual_steps":           _manual_ctx.get("registry") or {},
    }
    _v2_persist(sid, v2, session=session)

    print(
        f"[pipeline-v2] starting per-todo loop sid={sid[:12]} "
        f"spec={spec.get('id', '')[:12]} total_todos={total}",
        flush=True,
    )

    from . import session_manager  # noqa: PLC0415
    session_manager.update(sid, state=_sp.STATE_EXECUTING_PARALLEL)

    await _safe_send(wa_send, phone, _progress.say(session, "spec_approved", total=total), channel, chat_id)

    # ── 2026-05-24 Atlas freshness gate (single fire per spec) ──────
    # ONE invocation here, BEFORE the per-todo / DAG-parallel driver
    # fires. The earlier version of this gate lived inside
    # `_run_one_todo_full_pipeline_v2` (per-todo) and parallel-todo
    # asyncio.gather caused N simultaneous gate calls → N duplicate
    # "🔍 Refreshing…" messages + race-conditioned cache. Fixed by
    # moving it here: gather the UNION of project_ids across every
    # todo, fire the gate once, await before driver kicks. No race
    # possible — single coroutine, single message stream.
    try:
        from v2.atlas_freshness import (  # noqa: PLC0415
            ensure_projects_fresh,
        )
        from v2.atlas_freshness import (
            is_enabled as _atlas_freshness_enabled,
        )
        if _atlas_freshness_enabled():
            _spec_pids: list[str] = []
            _seen_pids: set[str] = set()
            for _t in approved_todos:
                for _p in (_t.get("project_ids") or []):
                    if _p and _p not in _seen_pids:
                        _seen_pids.add(_p)
                        _spec_pids.append(_p)
            if _spec_pids:
                _all_projects_for_gate = _sp._load_projects_json("projects") or {}
                _fresh_results = await ensure_projects_fresh(
                    project_ids=_spec_pids,
                    all_projects=_all_projects_for_gate,
                    session=session,
                    wa_send=wa_send,
                )
                print(
                    f"[pipeline-v2] atlas freshness gate sid={sid[:12]} "
                    f"projects={len(_spec_pids)}: {_fresh_results}",
                    flush=True,
                )
    except Exception as _afg_err:  # noqa: BLE001
        # Never block the spec on a gate failure — the analyzer will
        # work with whatever Atlas has, and the inject-and-re-analyze
        # handler (94df240) catches stale-data symptoms downstream.
        print(
            f"[pipeline-v2] atlas freshness gate crashed (fail-open): "
            f"{type(_afg_err).__name__}: {_afg_err}",
            flush=True,
        )

    from v2.single_agent import hook as _sa  # noqa: PLC0415 — single-agent-exec (off|shadow|on) + report-first
    if await _sa.take_over(session=session, spec=spec, approved_todos=approved_todos, wa_send=wa_send, sp2=__import__("sys").modules[__name__]):
        return
    # ── Phase 4 v2: DAG-parallel driver (flag-gated canary) ─────────
    # When dag-parallel-enabled, run independent project-chains
    # concurrently (verdict: serial WITHIN a project, parallel ACROSS
    # projects; the DAG resolves dependencies). Default OFF → the
    # existing serial _kickoff_todo_v2 chain runs, byte-for-byte
    # unchanged. The parallel driver is fully isolated code — it does
    # not touch the serial path.
    #
    # Only engages when the DAG built cleanly (`ok` + layers present).
    # A failed/absent DAG → serial fallback, because the parallel
    # driver needs the layer plan to honor dependency ordering.
    _dag_layers = _dag_payload.get("layers") or []
    if (total > 1
            and _dag_payload.get("ok")
            and _dag_layers):
        print(
            f"[pipeline-v2] DAG-parallel ENABLED — parallel layer driver "
            f"sid={sid[:12]} layers={len(_dag_layers)}",
            flush=True,
        )
        await _run_dag_parallel_v2(
            session=session, spec=spec, wa_send=wa_send, layers=_dag_layers,
        )
        return

    # Kick off todo 0. _kickoff_todo_v2 handles all subsequent steps:
    # run the todo, then either park for preview approval or roll up.
    await _kickoff_todo_v2(
        session=session, spec=spec, idx=0, feedback="", wa_send=wa_send,
    )


# ═════════════════════════════════════════════════════════════════════
# Phase 4 v2 — DAG-parallel driver
# ═════════════════════════════════════════════════════════════════════
# Cross-project parallelism. Honors the verdict (serial within a
# project — shared workspace; parallel across projects) and the DAG
# (layers run in order so dependencies hold; within a layer,
# project-disjoint todo-chains run concurrently). Fully isolated from
# the serial driver: when the flag is OFF, none of this runs.

# Per-session asyncio lock — serializes the brief read-modify-write of
# the shared `v2` JSONB blob when concurrent project-chains commit
# their results. The chains' analyze/plan/execute stay parallel; only
# the millisecond state-commit is serialized.
_V2_STATE_LOCKS: dict[str, asyncio.Lock] = {}


def _v2_state_lock(sid: str) -> asyncio.Lock:
    """The per-session state lock. One Lock per sid for the life of the
    spec run; dropped when the parallel driver finishes."""
    lk = _V2_STATE_LOCKS.get(sid)
    if lk is None:
        lk = asyncio.Lock()
        _V2_STATE_LOCKS[sid] = lk
    return lk


def _project_chains_in_layer(v2: dict, layer_idxs: list[int]) -> list[list[int]]:
    """Partition a DAG layer's todo indices into project-disjoint
    chains. Todos that share ANY edit-project land in the SAME chain
    (serial — they share one persistent workspace). Chains share no
    project → safe to run concurrently. Each chain is sorted by idx.
    """
    todo_ids = v2.get("todo_ids") or []
    idx_projects: dict[int, set] = {}
    for idx in layer_idxs:
        if 0 <= idx < len(todo_ids):
            t = _get_todo(todo_ids[idx]) or {}
            idx_projects[idx] = {p for p in (t.get("project_ids") or []) if p}

    parent: dict[int, int] = {idx: idx for idx in idx_projects}

    def _find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _union(a: int, b: int) -> None:
        ra, rb = _find(a), _find(b)
        if ra != rb:
            parent[rb] = ra

    proj_owner: dict[str, int] = {}
    for idx, pids in idx_projects.items():
        for p in pids:
            if p in proj_owner:
                _union(proj_owner[p], idx)
            else:
                proj_owner[p] = idx

    chains: dict[int, list[int]] = {}
    for idx in idx_projects:
        chains.setdefault(_find(idx), []).append(idx)
    # Deterministic order: chains sorted by their smallest idx.
    return sorted((sorted(c) for c in chains.values()), key=lambda c: c[0])


async def _run_dag_parallel_v2(
    *, session: dict, spec: dict, wa_send: Callable, layers: list,
) -> None:
    """Drive the spec layer-by-layer; within each layer run the
    project-disjoint todo-chains concurrently. Finalize once at the end.

    `layers` is the DAG layer plan ([[idx,...], ...]) passed straight
    from `run_per_todo_pipeline_serial_v2` — the caller already
    verified the DAG built cleanly.
    """
    sid = session["id"]
    phone = session["phone"]
    channel = session.get("channel", "web") or "web"
    chat_id = session.get("chat_id", phone) or phone

    # Hold the session kickoff lock for the whole run — one container
    # drives this session; v2/heartbeat.py refreshes the lock every 30s.
    from v2.heartbeat import (  # noqa: PLC0415
        release_session_kickoff,
        try_acquire_session_kickoff,
    )
    if not try_acquire_session_kickoff(sid):
        print(
            f"[pipeline-v2] DAG-parallel: another container holds "
            f"sid={sid[:12]} — bailing",
            flush=True,
        )
        return

    try:
        v2 = _v2_data_from_session(session) or {}
        total = int(v2.get("total", 0))
        layers = list(layers or [])
        # Defensive: an empty layer plan → treat every todo as one
        # layer (still correct — _project_chains_in_layer fans it out).
        if not layers:
            layers = [list(range(total))]
        print(
            f"[pipeline-v2] DAG-parallel START sid={sid[:12]} "
            f"layers={len(layers)} todos={total}",
            flush=True,
        )

        from v2.cancellation import (
            OperationCancelled as _OC,
        )
        from v2.cancellation import (  # noqa: PLC0415
            check_cancelled as _cc,
        )

        for layer_pos, layer_idxs in enumerate(layers):
            layer_idxs = [i for i in (layer_idxs or []) if 0 <= i < total]
            if not layer_idxs:
                continue
            # Cancel gate at every layer boundary.
            try:
                _cc(sid, why=f"dag_parallel.layer={layer_pos}",
                    force_refresh=True, spec_id=spec.get("id", "") or "",
                    tenant_id=session.get("tenant_id", "") or "")
            except _OC:
                print(
                    f"[pipeline-v2] DAG-parallel: cancelled before layer "
                    f"{layer_pos + 1} sid={sid[:12]}",
                    flush=True,
                )
                return

            # ── Approval-park halt gate at every layer boundary ─────
            # If a chain in the previous layer hit the sensitive-scope
            # gate and parked the session in awaiting_approval, do NOT
            # start the next layer. The approval-reply handler will
            # resume the spec via spec_pipeline_resumer. Prod regression
            # 2026-05-22 S-XJXEPD: T2 parked at 22:03, but layers 2–4
            # still fired, the heartbeat watchdog killed them one by
            # one, and the spec ended `failed` with 2 orphaned branches
            # never converted to PRs.
            try:
                import db as _db_halt  # noqa: PLC0415
                with _db_halt.get_cursor() as _cur_halt:
                    _cur_halt.execute(
                        "SELECT state FROM v2_sessions WHERE id = %s",
                        (sid,),
                    )
                    _row_halt = _cur_halt.fetchone()
                    _state_halt = (
                        (_row_halt or {}).get("state") or ""
                    ).strip().lower()
                if _state_halt in _pp.HALT_STATES:
                    print(
                        f"[pipeline-v2] DAG-parallel: session sid={sid[:12]} "
                        f"is '{_state_halt}' before layer {layer_pos + 1} — "
                        f"halting (resumer will pick up after reply)",
                        flush=True,
                    )
                    return
            except Exception as _halt_err:
                # Best-effort: if the halt check itself crashes, log + go
                # — better to over-run than to silently halt forever.
                print(
                    f"[pipeline-v2] DAG-parallel: awaiting_approval check "
                    f"failed before layer {layer_pos + 1} (continuing): "
                    f"{_halt_err}",
                    flush=True,
                )

            chains = _project_chains_in_layer(v2, layer_idxs)
            print(
                f"[pipeline-v2] DAG-parallel layer {layer_pos + 1}/"
                f"{len(layers)}: {len(layer_idxs)} todo(s) → "
                f"{len(chains)} parallel chain(s) sid={sid[:12]}",
                flush=True,
            )
            # 2026-09-30 (OOM-wedge fix): each project chain clones a
            # repo, runs a build and can drive a browser — a HEAVY
            # branch (hundreds of MB–GBs of RSS). This layer-level
            # gather had NO concurrency bound: a wide layer fanned out
            # every project-disjoint chain at once, which is exactly how
            # a spec_executing_parallel spec OOM-wedged the 8GB box.
            # Route every chain through the memory-aware governor so it
            # serializes / holds new chains when RAM is low, then fails
            # open on a bounded timeout (never blocks the layer forever).
            # Governor OFF (parallel-governor false) or unreadable
            # memory → byte-for-byte the old behavior.
            from v2.parallel_governor import MemoryGovernor  # noqa: PLC0415

            _layer_gov = MemoryGovernor(cap=len(chains), name="dag_chain")

            async def _run_chain_governed(_ch):
                async with _layer_gov.admit():
                    return await _run_project_chain_v2(
                        session=session, spec=spec,
                        chain_idxs=_ch, wa_send=wa_send,
                    )

            results = await asyncio.gather(
                *[_run_chain_governed(ch) for ch in chains],
                return_exceptions=True,
            )
            for ch, res in zip(chains, results):
                if isinstance(res, BaseException):
                    print(
                        f"[pipeline-v2] DAG-parallel chain {ch} crashed "
                        f"(non-fatal — finalize-gate surfaces it): "
                        f"{type(res).__name__}: {str(res)[:200]}",
                        flush=True,
                    )

        _parked_after_last = _pp.parked_session_state(sid)
        if _parked_after_last:
            _v2_log().info(
                "pipeline_v2.dag_parallel_parked_after_last_layer",
                session_id=sid[:14], state=_parked_after_last,
            )
            return
        print(
            f"[pipeline-v2] DAG-parallel: all layers done — finalizing "
            f"sid={sid[:12]}",
            flush=True,
        )
        # ── Bump todo_idx so finalize gates that check `idx >= total`
        # pass. The serial path advances todo_idx in
        # `_after_todo_pipeline_result_v2`; the parallel chain skips
        # that, so without this bump, `todo_idx` sits at whatever it
        # was when the DAG started (typically 0) even after every
        # layer completes. Prod regression 2026-05-22 S-XJXEPD: 7/7
        # completed_todos recorded, branches pushed for 2 projects,
        # but todo_idx=0 → downstream rollup/PR-open paths that
        # consult idx underflow their loops and the spec ends with
        # zero PRs despite the work being done.
        async with _v2_state_lock(sid):
            _v2_done = _v2_data_from_session(session) or {}
            _total_done = int(_v2_done.get("total", 0))
            if _total_done > 0 and _v2_done.get("todo_idx", 0) < _total_done:
                _v2_done["todo_idx"] = _total_done
                _v2_persist(sid, _v2_done, session=session)
        await _tm.flush(spec.get("id", "") or "")   # held step posts out before the result
        await _finalize_per_todo_pipeline_v2(session=session, wa_send=wa_send)
    finally:
        await _tm.flush(spec.get("id", "") or "")   # a cancelled / parked run leaves none waiting
        try:
            release_session_kickoff(sid)
        except Exception as _rel_err:
            print(f"[pipeline-v2] DAG-parallel: release_session_kickoff failed sid={sid[:12]}: {_rel_err}", flush=True)
        _V2_STATE_LOCKS.pop(sid, None)


async def _run_project_chain_v2(
    *, session: dict, spec: dict, chain_idxs: list[int], wa_send: Callable,
) -> None:
    """Run one project-chain's todos SERIALLY (verdict: same project =
    serial). Sibling chains run concurrently via the gather above."""
    for idx in chain_idxs:
        await _run_one_todo_parallel_v2(
            session=session, spec=spec, idx=idx, wa_send=wa_send,
        )


def _retry_feedback(attempt: int, prev_error) -> str:
    """Concrete, root-cause-targeted retry guidance (P5).

    The old generic "try a different approach" let the model thrash again to the
    round cap. The dominant retry trigger is EXECUTOR_ZERO_FILE_CHANGE (the model
    explored but never wrote), so when that's the cause we explicitly demand
    edits-first and forbid re-reading. Pure + unit-tested."""
    if attempt <= 1:
        return ""
    if _cr.is_contract_redo(prev_error):
        return _cr.contract_redo_feedback(prev_error)   # the directive WHOLE
    err = str(prev_error or "(no error)")[:400]
    low = err.lower()
    zero = ("0 file" in low) or ("zero_file" in low)
    empty_plan = ("empty_plan" in low or "machine_plan has no" in low
                  or "research-only or placeholder" in low)
    contradicted = "contradicted_no_change" in low
    self_serve = "self_serve_diagnostic" in low
    attach_given = _attctx.REDIRECT_PREFIX in low
    # 2026-10-15 (spec_e4a920d5, Example "add trainer English-name field"): the
    # planner parked a clarification on the customer FIVE times for an ADDITIVE
    # request — each re-drive it searched the code, found the English-name column
    # does NOT exist on MAS_DEF_Trainers, and asked AGAIN instead of building it.
    # #609 caps that loop (the per-conversation ask budget), but the exhaust path
    # fell through to the generic tail so the field still never got built. When
    # the budget is exhausted, asking is already banned — so this retry must
    # redirect the planner to DECIDE and BUILD (absence of a NEW field IS the
    # task), never to ask or to treat the not-yet-existing thing as a blocker.
    # Keyed on the error PREFIX (language-agnostic — the question may be Arabic)
    # and placed FIRST among the string arms (after the contract-redo guard) so
    # the <=150 chars of embedded question text can't trip a later arm. Completes
    # #609; complementary to #610/#611, not a second cap.
    clar_exhausted = "clarification_budget_exhausted" in low
    if clar_exhausted:
        tail = (
            "You have ALREADY asked the customer the maximum number of "
            "clarifying questions for this request — asking AGAIN is FORBIDDEN "
            "on this retry (do NOT emit ASK_USER). DECIDE and BUILD now. If the "
            "request asks to ADD a NEW field / column / page / button / feature, "
            "the fact that it does not yet exist in the code IS the task — never "
            "treat that absence as a blocker and never ask the customer where it "
            "is: CREATE it (e.g. the column + its migration + the add / edit / "
            "display wire-up) by following the conventions of the nearest sibling "
            "field, using safe nullable / optional defaults so existing rows are "
            "unaffected. State every assumption you make in your customer_summary. "
            "Declare BLOCKED ONLY for a genuine EXTERNAL blocker — a credential or "
            "a decision that ONLY the customer can give — never because the thing "
            "to build is absent."
        )
    elif attach_given:
        tail = _attctx.retry_directive()
    elif self_serve:
        # The planner tried to make the CUSTOMER read logs / run the endpoint /
        # locate a file — read-only investigation it must do itself (2026-09-28).
        tail = (
            "You asked the CUSTOMER to read logs, run/reproduce the endpoint, or "
            "find a file — that is READ-ONLY investigation you do YOURSELF, never "
            "offload. Do it NOW with your own tools: search_codebase / find_files "
            "to locate the handler, read_file to inspect it, run_command for a "
            "read-only build/test/grep, and the live logs when available. Verify "
            "your own hypothesis (e.g. a string-vs-numeric id mismatch) IN THE CODE "
            "and make the concrete fix. Only ask the customer for a DECISION or a "
            "SECRET that ONLY they know — never for diagnostics you can gather."
        )
    elif contradicted:
        # The customer REVISED this spec asserting it's still broken, yet the
        # executor returned NO_CHANGES_NEEDED again (spec_ca3b9712: "already
        # includes SCORM-as-course entries" vs customer "it's a Backend v1
        # bug!"). A repeat no-change is not acceptable — force a real fix.
        tail = (
            "The customer already REJECTED a 'no changes needed' answer for this "
            "exact request and confirmed the behaviour is genuinely BROKEN. Do "
            "NOT return NO_CHANGES_NEEDED again.\n"
            "LOCALIZE the exact code path the customer describes: use your atlas "
            "tools (atlas_lookup / atlas_endpoint / atlas_table) to resolve every "
            "named endpoint / service / table to a CONCRETE file, then verify on "
            "disk whether the reported behaviour actually holds — do not trust a "
            "prior 'it already works' conclusion. Make the concrete edit that "
            "fixes it.\n"
            "ONLY if, after genuinely looking, you cannot locate the code to "
            "change, declare BLOCKED and name the SPECIFIC missing piece — never "
            "a bare no-change."
        )
    elif empty_plan:
        # Root fix for the planner_emitted_empty_plan glitch (prod spec_db2779):
        # the planner returned a research/placeholder plan with no file targets
        # and no terminal marker. Make the retry demand a concrete plan OR an
        # explicit terminal — never an empty plan again.
        tail = (
            "Your previous PLAN was EMPTY — no files_to_modify / files_to_create "
            "/ files_to_delete and no NO_CHANGES_NEEDED / ASK_USER / BLOCKED "
            "marker (a research-only / placeholder output).\n"
            "First LOCALIZE, don't guess: for every service, class, endpoint or "
            "table the task or the analysis NAMES, call your atlas tools "
            "(atlas_lookup / atlas_endpoint / atlas_table) to resolve it to a "
            "CONCRETE file, then plan the edit THERE. You are wiring into code "
            "that already EXISTS — find the exact call site, don't rebuild it.\n"
            "Then either emit a CONCRETE plan naming the exact files to change, "
            "OR — only if you genuinely cannot locate an EXISTING piece you must "
            "modify — declare BLOCKED and name the SPECIFIC thing you couldn't "
            "find so the customer can point you to it. A NEW/absent endpoint or "
            "feature is NOT a block: you BUILD it from the existing sibling "
            "service. Never return an empty or placeholder plan again."
        )
    elif zero:
        tail = (
            "You explored the code but wrote 0 files — this todo is NOT done "
            "until you EDIT files. Open the specific files this todo needs and "
            "make the concrete edits FIRST; do NOT re-read or re-search what you "
            "already saw."
        )
    else:
        tail = (
            "Change approach: pin down the exact files to edit and make the "
            "concrete changes directly; do not repeat the previous attempt's steps."
        )
    return f"AUTO-RETRY — the previous attempt FAILED.\nReason: {err}\n{tail}"


def _todo_diff_text(spec: dict, result: dict) -> str:
    """Best-effort per-todo unified diff (pre-spec base → HEAD) across ALL the
    todo's milestone projects — a cross-project effect in a non-first project
    must not read stubby (fable review). "" on any skip (never fabricate a
    stub). TELEMETRY only; the honest-completion gate RECOMPUTES at finalize."""
    try:

        from v2 import workspace_pool  # noqa: PLC0415
        project_ids = [str(m["project_id"]).strip()
                       for m in (result.get("milestones") or [])
                       if isinstance(m, dict) and m.get("project_id")]
        spec_id = str((spec or {}).get("id") or "").strip()
        if not (project_ids and spec_id):
            return ""
        diffs: list[str] = []
        for project_id in dict.fromkeys(project_ids):  # de-dupe, keep order
            path = workspace_pool.workspace_path(spec_id, project_id)
            if not workspace_pool.has_existing_checkout(path):
                continue

            def _git(*args, _p=path):
                return _scrubbed_run(["git", *args], cwd=_p,
                                      capture_output=True, text=True, timeout=30)
            head = _git("rev-parse", "HEAD")
            parent = _redgreen_parent_sha(_git) if head.returncode == 0 else ""
            if parent:
                diffs.append(_git("diff", parent, head.stdout.strip()).stdout or "")
        return "\n".join(d for d in diffs if d)
    except Exception as _dt_err:  # noqa: BLE001
        _v2_log().debug("todo_diff_text skipped: %s", type(_dt_err).__name__)
        return ""


def _compute_stub_verdict(spec: dict, criteria: list, result: dict):
    """High-confidence no-op verdict for a todo's EFFECT-requiring criteria.

    Returns {is_stub, criterion, reason} on a confident stub, a benign
    {is_stub: False} when the diff was available and clean, or None when we
    couldn't check (no diff / no effect criterion) — the caller then omits the
    field. Pure w.r.t. the build outcome; never raises."""
    try:
        from v2.agents.stub_detector import (  # noqa: PLC0415
            criterion_requires_effect,
            looks_like_stub,
        )
        eff = [c for c in (criteria or [])
               if isinstance(c, str) and criterion_requires_effect(c)]
        if not eff:
            return None
        diff = _todo_diff_text(spec, result)
        if not diff.strip():
            return None
        for c in eff:
            reason = looks_like_stub(c, diff)
            if reason:
                return {"is_stub": True, "criterion": c[:160], "reason": reason}
        return {"is_stub": False, "criterion": "", "reason": ""}
    except Exception as _se:  # noqa: BLE001
        _v2_log().debug("stub_verdict skipped: %s", type(_se).__name__)
        return None


def _shadow_acceptance(spec: dict, todo: dict, result: dict) -> None:
    """Q1 (shadow, log-only): after a todo reports success, check its DESIGN
    acceptance criteria against the delivered code and LOG the verdict. Never
    changes the build outcome — this is the observability that would have
    surfaced the 2026-06-20 Website-bundle skip ("acceptance UNMET") instead of
    a silent partial_success. Strict enforcement is a separate slice gated by
    feature-acceptance-gate, flipped only after shadow data shows no false
    positives. Fail-safe: any error is swallowed — acceptance MUST NOT break the
    pipeline."""
    try:
        from v2.agents.acceptance_wiring import acceptance_criteria_for_todo  # noqa: PLC0415,E501
        from v2.feature_acceptance import (  # noqa: PLC0415
            acceptance_shadow,
        )
        # Structured criteria (analysis.acceptance_coverage) matched by
        # todo.data.title — the old plain-string/no-title call was a no-op.
        criteria = acceptance_criteria_for_todo(spec, todo)
        changed = [f for m in (result.get("milestones") or []) for f in ((m or {}).get("files_changed") or [])]
        verdict = __import__("v2.spec_review_rules", fromlist=["_"]).acceptance_verdict(  # step-security-check
            spec, todo, criteria, changed, acceptance_shadow)
        if verdict is None:
            return
        # Persist the verdict (2026-08-11 line audit, Subsystem 5 #4): it was
        # computed then THROWN AWAY on the v2 path — the enforce branch lived
        # only in legacy v1, so a "completed" spec that missed its own design
        # acceptance criteria never reflected it. Store it durably on the todo
        # (JSONB merge) so finalize + admin can see it and the gate can act on
        # it. Inside the enclosing best-effort try — never breaks the pipeline.
        _todo_id = str(todo.get("id") or "").strip()
        _todo_data = {"acceptance_verdict": verdict}
        # High-confidence STUB check (2026-09-30, spec_3a0569): a milestone that
        # DID change files can still be a body-level no-op (log + return, zero
        # effect) for a criterion that requires an effect (save/send/charge).
        # `no_files_changed` can't catch that. Compute a per-todo `stub_verdict`
        # off the real diff so the honest-completion gate can act at finalize.
        # Best-effort, fully fail-open — never changes this build outcome.
        _stub_v = _compute_stub_verdict(spec, criteria, result)
        if _stub_v is not None:
            _todo_data["stub_verdict"] = _stub_v
        if _todo_id:
            from v2.spec import update_todo as _ut  # noqa: PLC0415
            _ut(_todo_id, data=_todo_data)
        _title = (todo.get("title") or todo.get("description") or "")[:50]
        if not verdict["ok"]:
            print(
                f"[acceptance:{'shadow'}] ⚠️ todo '{_title}' UNMET "
                f"({verdict['reason']}): {verdict['detail']}",
                flush=True,
            )
        else:
            print(
                f"[acceptance:{'shadow'}] todo '{_title}' ok — {verdict['detail']}",
                flush=True,
            )
    except Exception as _ae:  # noqa: BLE001
        print(f"[acceptance] shadow check skipped (non-fatal): {_ae}", flush=True)


# ── red→green behavioural proof (shadow, off by default) ─────────────────
# Keeps a strong ref to in-flight probes so the event loop doesn't GC them.
_REDGREEN_TASKS: set = set()


def _rg_make_worktree(repo_path: str, branch: str):
    """Create a DETACHED git worktree UNDER the workspaces root (so
    run_local_test routes to the BUILDER, which has the toolchains — a worktree
    in /tmp would fall back to the agent container and fail every non-Python
    stack) and symlink existing dependency dirs (node_modules/.venv/…) so the
    test command can actually run (a fresh worktree has none → false red→red).
    Returns (ok, path). Never raises."""
    import os
    root = os.getenv("WORKSPACES_ROOT", "/workspaces").rstrip("/")
    wt = os.path.join(root, "_redgreen", branch)
    try:
        _scrubbed_run(["git", "worktree", "remove", "--force", wt],
                       cwd=repo_path, capture_output=True, timeout=60)
        os.makedirs(os.path.dirname(wt), exist_ok=True)
        r = _scrubbed_run(
            ["git", "worktree", "add", "--detach", "--force", wt, "HEAD"],
            cwd=repo_path, capture_output=True, text=True, timeout=120,
        )
        if r.returncode != 0:
            return False, (r.stderr or "worktree add failed")[:160]
        for dep in ("node_modules", ".venv", "venv", "vendor", "packages"):
            src = os.path.join(repo_path, dep)
            dst = os.path.join(wt, dep)
            if os.path.isdir(src) and not os.path.exists(dst):
                try:
                    os.symlink(src, dst)
                except OSError:
                    pass
        return True, wt
    except Exception as e:  # noqa: BLE001
        return False, f"{type(e).__name__}: {str(e)[:140]}"


def _rg_remove_worktree(repo_path: str, wt: str) -> bool:
    try:
        _scrubbed_run(["git", "worktree", "remove", "--force", wt],
                       cwd=repo_path, capture_output=True, timeout=60)
        _scrubbed_run(["git", "worktree", "prune"],
                       cwd=repo_path, capture_output=True, timeout=30)
        return True
    except Exception:  # noqa: BLE001
        return False


def _redgreen_parent_sha(git_fn) -> str:
    """The commit to anchor red→green against — the branch's PRE-SPEC base, NOT
    HEAD^1 (2026-08-11 line audit, Subsystem 5 #5).

    HEAD^1 is only the second-to-last commit, so on an accumulated branch (a
    multi-todo spec, or a multi-commit fix) `parent..HEAD` captures ONLY the last
    commit's delta — the red side is already partly fixed, so the generated test
    can't reproduce the bug and the verdict is a false 'inconclusive'. Anchor at
    the fork point from the repo's default branch (git merge-base) so red = the
    customer's ORIGINAL state and green = HEAD with all of the spec's fixes
    applied. Falls back to HEAD^1 when the base branch can't be resolved
    (detached checkout / no origin ref). `git_fn(*args)` runs git in the repo and
    returns a CompletedProcess.
    """
    base_ref = ""
    _sym = git_fn("symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if _sym.returncode == 0 and (_sym.stdout or "").strip():
        base_ref = _sym.stdout.strip()
    else:
        for _cand in ("origin/main", "origin/master", "main", "master"):
            _rp = git_fn("rev-parse", "--verify", "--quiet", _cand)
            if _rp.returncode == 0 and (_rp.stdout or "").strip():
                base_ref = _cand
                break
    if base_ref:
        _mb = git_fn("merge-base", "HEAD", base_ref)
        _head = git_fn("rev-parse", "HEAD")
        _sha = (_mb.stdout or "").strip() if _mb.returncode == 0 else ""
        # A real fork point that isn't HEAD itself is the anchor. (== HEAD means
        # no divergence from base — degenerate; fall through to HEAD^1.)
        if _sha and _sha != (_head.stdout or "").strip():
            return _sha
    _p = git_fn("rev-parse", "HEAD^1")
    return (_p.stdout or "").strip() if _p.returncode == 0 else ""


def _shadow_redgreen_blocking(spec: dict, todo: dict, result: dict,
                              sid: str, idx: int) -> Optional[dict]:
    """Runs in a WORKER THREAD (never the event loop). Resolve the live
    workspace + HEAD/parent SHAs + diff, generate a focused test, run it
    red→green in an isolated worktree, and LOG the verdict. Never raises;
    never touches `result` or the live working tree. Returns the proof
    summary dict when a verdict was reached (None on any skip) so `apply`
    mode can act on it back on the event loop."""
    try:

        print(f"[redgreen] shadow probe START sid={(sid or '')[:12]} todo={idx}", flush=True)
        from v2 import workspace_pool
        from v2.agents.acceptance_wiring import acceptance_criteria_for_todo
        from v2.agents.redgreen_framework import normalize_detect
        from v2.behavioral_redgreen import (
            proof_summary,
            prove_red_green,
            shadow_report,
        )
        from v2.redgreen_generator import generate_focused_test

        # 2026-09-11 (spec_d489ce): retarget dotnet at the project containing the
        # CHANGED files (see v2/agents/dotnet_target) so verification doesn't run
        # against the wrong .sln (→ generation_failed → completed_unverified).
        _rg_changed: list = []

        def _detect(repo, project=None):
            # Repair ratchet's "unknown" framework (CLAUDE.md fast-path never
            # sets it) so the generation prompt isn't poisoned with "Use unknown".
            from agent.ci.ratchet import detect_test_command as _dtc  # noqa: PLC0415
            from v2.agents.dotnet_target import retarget_dotnet  # noqa: PLC0415
            cmds = normalize_detect(_dtc(repo, project) or {})
            return retarget_dotnet(cmds, repo, _rg_changed)

        project_id = ""
        for m in (result.get("milestones") or []):
            if isinstance(m, dict) and m.get("project_id"):
                project_id = m["project_id"]
                if m.get("files_changed"):
                    _rg_changed = m.get("files_changed") or []
                    break
        if not project_id:
            print(f"[redgreen] shadow skip: no project_id in milestones sid={(sid or '')[:12]} todo={idx}", flush=True)
            return None
        # Spec-keyed checkout (2026-08-11 audit): the pool is keyed by SPEC id,
        # not session id — keying by sid always missed (sibling of the #381
        # reproduce-verify fix).
        spec_id = str((spec or {}).get("id") or sid or "").strip()
        path = workspace_pool.workspace_path(spec_id, project_id)
        if not workspace_pool.has_existing_checkout(path) or workspace_pool.redgreen_skip(spec_id, project_id):
            print(f"[redgreen] shadow skip: checkout gone at …{path[-48:]} spec={spec_id[:14]} sid={(sid or '')[:12]} todo={idx}", flush=True)
            return None

        def _git(*args):
            return _scrubbed_run(["git", *args], cwd=path,
                                  capture_output=True, text=True, timeout=30)
        head = _git("rev-parse", "HEAD")
        if head.returncode != 0:
            return None
        head_sha = head.stdout.strip()
        parent_sha = _redgreen_parent_sha(_git)  # pre-spec base, not HEAD^1
        if not parent_sha:
            return None
        diff = _git("diff", parent_sha, head_sha).stdout or ""

        todo_text = (todo.get("title") or todo.get("description") or "")
        criteria = acceptance_criteria_for_todo(spec, todo)

        proof = prove_red_green(
            repo_path=path, head_sha=head_sha, parent_sha=parent_sha,
            todo=todo_text, acceptance_criteria=criteria, diff=diff,
            generate_test=generate_focused_test, detect=_detect,
            make_worktree=_rg_make_worktree, remove_worktree=_rg_remove_worktree,
            worktree_branch=f"rg-{(sid or 'x')[:8]}-{idx}", timeout_s=120,
        )
        print(shadow_report(proof) + f" sid={(sid or '')[:12]} todo={idx}", flush=True)
        summary = proof_summary(proof)
        # Jev SECONDARY judgement (2026-09-21): when red→green did NOT confirm, ask
        # Jev — with the real diff in hand — whether meaningful work addressing the
        # request actually shipped. A confident yes lets the recorder lift the tier
        # from `unverified` to `judged` (a JUDGEMENT, weaker than a red→green proof,
        # but a real signal, not "nothing"). Fail-open: no key/flag/low-confidence
        # → jev_judged stays False and the tier is unchanged.
        try:
            if not proof.confirmed:
                from v2 import jev as _jev  # noqa: PLC0415
                # Phase 8: Jev gets the todo + its acceptance criteria and a real
                # diff digest (per-file +/- and the changed lines) instead of the
                # first 600 chars of 'diff --git' headers; its verdict + what it
                # saw are persisted on the spec for the next attempt and Ops.
                _jv_task = todo_text + (("\n\nAcceptance criteria:\n" + "\n".join(
                    f"- {c}" for c in (criteria or [])[:8])) if criteria else "")
                _jv = _jev.decide_exec_result(
                    task=_jv_task, ok=True, files_changed=_rg_changed or [],
                    diff_stat=_jev.diff_digest(str(diff or "")), response="", spec_id=spec_id)
                _jev.persist_exec_verdict(spec_id, f"todo{idx}", _jv,
                                          tenant_id=str((spec or {}).get("tenant_id") or "") or None)
                summary["jev_judged"] = bool(
                    _jv and _jv.get("real_work") is True
                    and _jv.get("false_completion") is not True)
                if _jv and _jv.get("false_completion") is True:  # success gate: hard blocker
                    _sgate.record_blocker(spec_id, _sgate.JEV_FALSE_COMPLETION, f"todo{idx}", "Jev FC on the diff")
        except Exception as _je:  # noqa: BLE001 — secondary signal never touches the proof
            _v2_log().debug("redgreen.jev_judged_skipped", error=type(_je).__name__)
        return summary
    except Exception as _re:  # noqa: BLE001
        print(f"[redgreen] shadow probe skipped (non-fatal): {_re}", flush=True)
        return None


def _schedule_shadow_redgreen(spec: dict, todo: dict, result: dict,
                              sid: str, idx: int) -> None:
    """Fire-and-forget the red→green probe on a background thread. OFF by
    default. Decoupled from the todo lifecycle ON PURPOSE:
    the probe is slow (LLM + 2 test runs) and must NOT extend the todo — a slow
    step on the live path looked like a stall in the 2026-05-18 freeze. Never
    blocks the loop, never raises."""
    try:

        from v2.behavioral_redgreen import note_paused
        note_paused((spec or {}).get("id") or sid); return  # noqa: E702
    except Exception as _se:  # noqa: BLE001
        print(f"[redgreen] schedule skipped (non-fatal): {_se}", flush=True)


# ═════════════════════════════════════════════════════════════════════
# REPRODUCE+VERIFY gate (2026-07-09) — prove a bug fix resolves the
# diagnosed failure before `completed`; else bounded repair/escalate.
# ═════════════════════════════════════════════════════════════════════

def _rv_bug_scope_open(session: dict) -> bool:
    """True when this is a bug-scope spec with a verifiable failure signal.
    Reads the same session.data channel the diagnosis pass writes. Pure;
    never raises."""
    try:
        from v2.reproduce_verify import signal_is_verifiable  # noqa: PLC0415
        data = (session.get("data") or {}) if isinstance(session, dict) else {}
        sc = str(data.get("discovery_scope_class") or "").strip().lower()
        if sc != "bug":
            return False
        return signal_is_verifiable(data.get("discovery_failure_signal"))
    except Exception as _e:  # noqa: BLE001
        _v2_log().debug("reproduce_verify gate-read failed: %s",
                        type(_e).__name__)
        return False


def _rv_pick_bug_milestone(all_ms_results: list, root_cause: Optional[dict]):
    """Choose the milestone whose fix to verify/repair. Prefer the one whose
    project matches the localized root_cause; else the last successful
    milestone that bears a real branch (the fix landed there). Returns the
    result dict or None."""
    _rc_proj = ""
    if isinstance(root_cause, dict):
        _rc_proj = str(root_cause.get("project_id") or "").strip()
    _candidates = [
        r for r in (all_ms_results or [])
        if isinstance(r, dict) and (r.get("branch") or "").strip()
        and r.get("ok") is not False and not r.get("no_changes")
    ]
    if not _candidates:
        return None
    if _rc_proj:
        for r in _candidates:
            if str(r.get("project_id") or "").strip() == _rc_proj:
                return r
    return _candidates[-1]


def _rv_probe_blocking(session: dict, ms_result: dict, sid: str) -> Optional[dict]:
    """WORKER-THREAD body: resolve the live workspace + HEAD/parent SHAs, generate a SYMPTOM-anchored repro test,
    run it red→green in an isolated worktree, and return the GateResult summary. Never raises; returns None on
    any skip. Mirrors `_shadow_redgreen_blocking` for the sandbox mechanics."""
    _rv_t0 = time.monotonic()
    try:

        from v2 import repro_reprove as _rr
        from v2 import workspace_pool
        from v2.agents.redgreen_framework import normalize_detect
        from v2.redgreen_generator import generate_focused_test
        from v2.reproduce_verify import result_summary, verify_bug_fix

        # 2026-09-11 (spec_d489ce): retarget dotnet at the changed project's .sln (see dotnet_target).
        _rv_changed = (ms_result.get("files_changed") or []) if isinstance(ms_result, dict) else []

        def _detect(repo, project=None):
            # Same "unknown"-framework repair as the redgreen probe. Needed here
            # for BOTH the proof label AND the dotnet timeout branch below.
            from agent.ci.ratchet import detect_test_command as _dtc  # noqa: PLC0415
            from v2.agents.dotnet_target import retarget_dotnet  # noqa: PLC0415
            cmds = normalize_detect(_dtc(repo, project) or {})
            return retarget_dotnet(cmds, repo, _rv_changed)

        data = (session.get("data") or {}) if isinstance(session, dict) else {}
        signal = data.get("discovery_failure_signal") or {}
        root_cause = data.get("discovery_root_cause") or {}

        project_id = str(ms_result.get("project_id") or "").strip()
        if not project_id:
            return None
        # 2026-08-11 line audit (Subsystem 5 #1): the workspace pool is keyed by
        # SPEC id everywhere it's created + read (see the ws_pool.workspace_path
        # calls at _run_one_todo / finalize / drop-verify). This probe keyed it
        # by SESSION id, so has_existing_checkout ALWAYS missed → the gate
        # skipped "checkout gone" on every run (dead gate). Resolve the spec id
        # the same way the rest of finalize does; fall back to sid only if the
        # session never recorded one.
        spec_id = str(
            data.get("spec_id")
            or (data.get("todo_pipeline_v2") or {}).get("spec_id")
            or sid
            or ""
        ).strip()
        path = workspace_pool.workspace_path(spec_id, project_id)
        if not workspace_pool.has_existing_checkout(path) or workspace_pool.redgreen_skip(spec_id, project_id):
            print(f"[reproduce_verify] skip: checkout gone at …{path[-48:]} "
                  f"spec={spec_id[:14]} sid={(sid or '')[:12]}", flush=True)
            return None

        def _git(*args):
            return _scrubbed_run(["git", *args], cwd=path,
                                  capture_output=True, text=True, timeout=30)
        head = _git("rev-parse", "HEAD")
        if head.returncode != 0:
            return None
        head_sha = head.stdout.strip()
        parent_sha = _redgreen_parent_sha(_git)  # pre-spec base, not HEAD^1
        if not parent_sha:
            return None
        diff = _git("diff", parent_sha, head_sha).stdout or ""

        # dotnet now builds before testing (the `--no-build` fix), and a fresh
        # worktree has no bin/obj — a cold restore + full-solution build can
        # blow the old 180s and false-fail the probe. Give dotnet more headroom
        # (2026-08-16, fable). Framework-aware so other stacks stay tight.
        try:
            # normalize_detect repairs ratchet's "unknown" → "dotnet" so this
            # branch actually fires on the Example tenant (CLAUDE.md fast-path).
            _rv_fw = _detect(path).get("framework", "")
        except Exception as _fw_err:  # noqa: BLE001
            _v2_log().debug("rv_framework_detect_skipped", error=str(_fw_err))
            _rv_fw = ""
        _rv_timeout = 420 if _rv_fw == "dotnet" else 180
        result = verify_bug_fix(
            repo_path=path, head_sha=head_sha, parent_sha=parent_sha,
            signal=signal, root_cause=root_cause, diff=diff,
            generate_test=generate_focused_test, detect=_detect,
            make_worktree=_rg_make_worktree, remove_worktree=_rg_remove_worktree,
            worktree_branch=f"rv-{(sid or 'x')[:8]}", timeout_s=_rv_timeout,
            acceptance_criteria=_rr.acceptance_of(spec_id), fallback_by=_rv_t0 + 240,   # repro-retry
        )
        from v2.reproduce_verify import shadow_report
        print(shadow_report(result) + f" sid={(sid or '')[:12]}", flush=True)
        return result_summary(result)
    except Exception as _rve:  # noqa: BLE001
        print(f"[reproduce_verify] probe skipped (non-fatal): {_rve}", flush=True)
        return None


async def _run_reproduce_verify_gate(
    *, session: dict, spec, all_ms_results: list, wa_send: Callable, sid: str,
) -> Optional[dict]:
    """Finalize entrypoint for the REPRODUCE+VERIFY gate.

    Returns None when the gate is OFF or doesn't apply (→ finalize is
    byte-for-byte today's). Otherwise returns a receipt dict:
        {apply, verified, gated_unverified, receipt, attempts}
    which the terminal-state block reads to decide `completed` vs
    `completed_unverified`. Never raises — every failure resolves to a
    non-blocking None or a SKIP receipt.

    Flow:
      1. Gate: bug-scope + verifiable signal + mode != off. Else → None.
      2. Pick the bug-fix milestone; run the symptom-anchored red→green.
      3. VERIFIED → done (clean completed allowed, source=reproduced).
      4. Not verified + shadow → log only, no repair, no state change.
      5. Not verified + apply → bounded repair/escalation (≤ budget),
         re-verify each time; if verified, done; if still not after the
         budget, mark gated_unverified (honest non-clean state, I1-safe).
    """
    from v2.reproduce_verify import (  # noqa: PLC0415
        GATE_VERIFIED,
    )
    if not _rv_bug_scope_open(session):
        return None

    data = (session.get("data") or {}) if isinstance(session, dict) else {}
    signal = data.get("discovery_failure_signal") or {}
    root_cause = data.get("discovery_root_cause") or {}

    ms_result = _rv_pick_bug_milestone(all_ms_results, root_cause)
    if ms_result is None:
        print(f"[reproduce_verify] no verifiable bug-fix milestone "
              f"sid={(sid or '')[:12]} — skip", flush=True)
        return {"apply": False, "verified": False,
                "gated_unverified": False,
                "receipt": {"action": "skip", "detail": "no_bug_milestone"},
                "attempts": 0}
    print(f"[reproduce_verify] gate START mode={'shadow'} sid={(sid or '')[:12]} "
          f"mid={(ms_result.get('milestone_id') or '')[:12]}", flush=True)

    # Attempt 0 — verify the fix as it stands.
    summary = await asyncio.to_thread(_rv_probe_blocking, session, ms_result, sid)
    if not summary:
        return {"apply": False, "verified": False, "gated_unverified": False,
                "receipt": {"action": "skip", "detail": "probe_none"},
                "attempts": 0}
    if summary.get("action") == GATE_VERIFIED:
        print(f"[reproduce_verify] VERIFIED (red→green) sid={(sid or '')[:12]}",
              flush=True)
        return {"apply": False, "verified": True, "gated_unverified": False,
                "receipt": summary, "attempts": 0}
    print(f"[reproduce_verify.shadow] would-repair action="
          f"{summary.get('action')} sid={(sid or '')[:12]} — shadow, "
          f"NO repair/gate", flush=True)
    return {"apply": False, "verified": False, "gated_unverified": False,
            "receipt": summary, "attempts": 0}


@contextlib.contextmanager
def _dag_retry_model_rung(attempt: int):
    """Set the cross-model retry rung for ONE DAG-parallel execution attempt,
    then restore it.

    2026-10-14 (spec_984af46a0, Example Backend v1 .NET): the SERIAL driver
    (`_kickoff_todo_v2`) sets `_retry_priority_var` per attempt so each retry
    runs on a DIFFERENT model — "three independent shots". The DAG-parallel path
    NEVER did, so all 3 attempts ran on the SAME primary executor model; when
    that model emitted ~0 parseable tool calls (0 writes — telemetry
    rounds=18-22, atlas=0/grep=0/read=0/write=0), every attempt failed
    IDENTICALLY and the todo exhausted with 0 files. Mirror the serial escalation
    (attempt N → rung N-1 → `_avail[N-1]`) so a retry escapes a stuck model.

    The var is task-local — each DAG chain is its own asyncio Task via the layer
    `gather`, so a set here never bleeds across sibling chains. Don't re-gate on
    SQ_CROSS_MODEL_RETRY here; the resolver (`_get_litellm_model`) honours it,
    exactly as the serial path relies on. Best-effort: a set/reset failure is
    logged, never raised, so the attempt simply runs on the primary model."""
    token = None
    try:
        from claude_runner import _retry_priority_var as _rpv  # noqa: PLC0415
        token = _rpv.set(max(0, attempt - 1))
    except Exception as _e:  # noqa: BLE001
        _v2_log().warning("dag_cross_model_retry_priority_set_failed",
                          error=str(_e)[:160])
    try:
        yield
    finally:
        if token is not None:
            try:
                from claude_runner import _retry_priority_var as _rpv  # noqa: PLC0415
                _rpv.reset(token)
            except (ValueError, LookupError) as _e:
                _v2_log().debug("dag_retry_rung_reset_skipped", error=str(_e)[:80])


async def _run_one_todo_parallel_v2(
    *, session: dict, spec: dict, idx: int, wa_send: Callable,
) -> None:
    """Run ONE todo to a terminal state under the parallel driver:
    analyze+plan+execute via the shared `_run_one_todo_full_pipeline_v2`,
    auto-retry on failure, then commit the result into the shared v2
    blob under the per-session lock + push the branch for durability.

    This is the parallel-path analogue of `_kickoff_todo_v2_impl` +
    `_after_todo_pipeline_result_v2`, minus advancement (the layer
    driver owns advancement) and minus the L2/L3 mid-spec checkpoints
    (the one finalize build is authoritative).
    """
    sid = session["id"]
    phone = session["phone"]
    channel = session.get("channel", "web") or "web"
    chat_id = session.get("chat_id", phone) or phone

    from v2.spec import list_milestones_for_todo  # noqa: PLC0415

    v2 = _v2_data_from_session(session) or {}
    total = int(v2.get("total", 0))
    todo_ids = v2.get("todo_ids") or []
    if not (0 <= idx < len(todo_ids)):
        return
    todo_id = todo_ids[idx]
    todo = _get_todo(todo_id) or {}

    max_attempts = int(os.getenv("SQ_MAX_ATTEMPTS_PER_TODO", "3") or 3)
    todo_result: dict = {}
    _siel_prev_failed: dict = {}  # SIEL: last failed attempt's result (Model A)
    # SISA: preserve the last attributable per-attempt error across DAG-parallel
    # retries, so an empty FINAL error doesn't collapse to "exhausted retries"
    # (finalize_contracts.dag_mark_todo_failed) → "unknown". Mirrors the serial
    # path's v2["last_real_error_per_todo"] stash. Local (this todo's idx only).
    _dag_real_err: dict = {}
    _zc_hist, _zc_now = [], False   # zero-change attempts: evidence → re-plan; real reason on exhaustion

    for attempt in range(1, max_attempts + 1):
        # Refresh todo from DB at the top of each retry so the analyzer's
        # resume short-circuit (spec_pipeline._analyze_todo lines 599-627)
        # sees the analysis_ok=True that attempt N-1 just persisted.
        # Without this, every retry re-runs the analyzer LLM call from a
        # stale todo snapshot — and if a sibling milestone flipped
        # session.state='failed', the engine cancel_check fires at round 1
        # and writes empty failure state over the cached success. Incident
        # 2026-05-25 spec_8fed9931 todo_4b793cd5b.
        if attempt > 1:
            todo = _get_todo(todo_id) or todo
        if not todo:
            todo_result = {
                "todo_id": todo_id, "ok": False, "milestones": [],
                "error": "todo vanished from DB",
                "idx": idx, "attempt_no": attempt,
            }
            break

        milestones = list_milestones_for_todo(todo_id) or []
        pending = [
            m for m in milestones
            if (m.get("status") or "").lower()
            not in {"complete", "skipped", "cancelled", "failed"}
        ]
        if not pending:
            todo_result = {
                "todo_id": todo_id, "ok": True, "milestones": [],
                "note": "no executable milestones",
                "idx": idx, "attempt_no": attempt,
            }
            break
        _desc = _strip_internal_ids(_manual.step_title(todo)) or todo_id  # never cut mid-sentence
        await _todo_started(
            wa_send, session=session, spec=spec, todo=todo, idx=idx,
            total=total,
            legacy_text=(
                f"\n═════ Todo {idx + 1}/{total}: *{_desc}* ═════\n"
                f"🔍 Analyzing..."
            ),
        )

        # Snapshot the shared state under the lock (brief read).
        async with _v2_state_lock(sid):
            v2 = _v2_data_from_session(session) or {}
            branches = __import__("v2.followup_pr_reads", fromlist=["_"]).seed_v2(session, v2, "dag_todo")  # F2: re-seeded after a retry rebuild (identity otherwise)
            last_touch = _pairs_to_dict(v2.get("last_touch_per_project") or [])
            completed = list(v2.get("completed_todos") or [])

        _feedback = _retry_feedback(attempt, (todo_result or {}).get("error"))
        # SIEL measure-p (A1): randomized lesson injection on the retry
        # suffix + a siel_measure spine event for both arms (see module).
        from v2.orchestration.siel_measure import augment_retry_feedback  # noqa: PLC0415
        _feedback = augment_retry_feedback(
            _feedback, spec_id=spec.get("id") or "",
            tenant_id=(session.get("tenant_id") or "") if isinstance(session, dict) else "",
            step="execution", todo_idx=idx, attempt=attempt, session_id=sid)
        _feedback, _zc_now = _zcr.before_attempt(_zc_hist, _zc_now, _feedback, _zc_ws_paths(session, todo))
        # Cross-model retry escalation (DAG parity with the serial driver):
        # attempt N runs on the Nth chain model so a retry escapes a stuck
        # executor model. See `_dag_retry_model_rung` for the full rationale.
        with _dag_retry_model_rung(attempt):
            result = await _run_one_todo_full_pipeline_v2(
                session=session, spec=spec, todo=todo, todo_idx=idx, total=total,
                pending_milestones=pending,
                branches_per_project=branches,
                last_touch_per_project=last_touch,
                completed_todos=completed,
                feedback=_feedback, wa_send=wa_send,
            )
        todo_result = {**result, "idx": idx, "attempt_no": attempt}
        # ── Sensitive-scope approval park ───────────────────────────────
        # If any milestone returned awaiting_approval=True, the gate has
        # already (a) persisted session.approval_request, (b) flipped
        # session.state to 'awaiting_approval', (c) notified customer +
        # approver. DO NOT retry — retrying just re-hits the same gate
        # and burns a layer of attempts (prod 2026-05-22 S-XJXEPD/T2:
        # 3 retries × 2 todos × ~10min each before exhaustion, all the
        # while the rest of the spec kept running on other chains). The
        # approval-reply handler is the only thing that should re-fire
        # this todo (via spec_pipeline_resumer.resume_after_approval_decision).
        _park_kind = _pp.parked_kind(result) or ("manual_step" if result.get("manual_step") else "")
        if _park_kind == "manual_step":  # first-cut stamp -> the full step for the final block
            _manual.runtime_detect(todo, todo_result, session=session, spec=spec)
        if _park_kind:
            print(
                f"[pipeline-v2] DAG-parallel todo {idx + 1}/{total} parked "
                f"for {_park_kind} (sid={sid[:12]}) — abort chain, no retry",
                flush=True,
            )
            break
        if result.get("ok"):
            _shadow_acceptance(spec, todo, result)  # Q1 shadow — log-only, fail-safe
            siel_hooks.record_escalation(  # SIEL Week-1 passive contrastive log (A-fail→B-pass)
                session, spec, todo, idx, attempt, _siel_prev_failed, result)
            # (red→green is scheduled once in _run_one_todo_full_pipeline_v2.)
            # Contract enforcement (Layer A route_lock BINDING + Layer B
            # feedforward) — 2026-07-23 ROOT FIX: the DAG-parallel path SKIPPED
            # this (only the serial _after_todo_pipeline_result_v2 ran it), so a
            # cross-repo spy that took the parallel chain shipped route
            # divergence UN-prevented (spec_89fc59: consumer emitted
            # /account/authenticatea-otp vs contract /authenticate-otp with ZERO
            # route_lock events). Run it at the per-todo success point; a
            # violation flips todo_result.ok→False with a corrective directive so
            # the loop RE-DOES onto the contract route instead of breaking.
            _enforce_contracts_after_todo(session, spec, todo, todo_result, idx)
            # Consume the customer's revise-contradiction: a no-change the
            # customer already rejected ("it's a Backend v1 bug!") is flipped to a
            # bounded one-shot re-do instead of a silent no_changes_needed
            # (spec_ca3b9712 — this path). Skips if a prior guard already flipped.
            _enforce_revise_contradiction_after_todo(session, spec, todo_result, idx)
            if todo_result.get("ok"):
                break
            # else: route_lock forced a bounded re-do — fall through to retry.
        print(
            f"[pipeline-v2] DAG-parallel todo {idx + 1}/{total} attempt "
            f"{attempt}/{max_attempts} failed — "
            f"{'retrying' if attempt < max_attempts else 'exhausted'} "
            f"(sid={sid[:12]})",
            flush=True,
        )
        _siel_prev_failed = todo_result  # SIEL: remember A's failure for the contrastive log
        _zc_now = _zcr.after_attempt(_zc_hist, attempt, todo_result, _zc_ws_paths(session, todo), f"{idx + 1}/{total} {sid[:12]}")
        if _manual.runtime_detect(todo, todo_result, session=session, spec=spec) or _zcr.refusal_repeat_stop(_zc_hist, _zc_now) or _sp._vs.same_answer_stop(todo_result):
            break  # a settings change outside the code / same writes refused twice
        if attempt < max_attempts:
            # ── 2026-06-03 conversation poisoning fix ──
            # When a failed attempt produced ZERO file changes (the
            # GATE 3 "execution produced 0 file changes" failure mode),
            # the prior attempt's _squadcode_conversation.json is pure
            # poison for the next attempt:
            #   - it contains the model's failed exploration of
            #     dead-end greps and read_files
            #   - the next attempt LOADS that conversation and APPENDS
            #     to it, so the model sees its own confused prior
            #     traversal in its context window
            #   - 40 more rounds of context-poisoned exploration → 0
            #     files again → retry → 0 files again
            # Live failure 2026-06-03 (spec_9775d2d9dfc94551 Example
            # TUS): attempt 1 saved 95 messages (~64K tokens), attempt
            # 2 loaded those 95 and saved 176 (~113K tokens). Customer
            # saw 🔧 Running... ❌ Running... ❌ Running... every ~6min.
            #
            # `reset_to_head` / `reclone_from_remote` deliberately
            # PRESERVE the conversation across normal retries (so the
            # model remembers what it tried last attempt) — but that's
            # only useful when the prior attempt MADE PROGRESS. When
            # `write_file_calls=0` the prior conversation is teaching
            # the model how to fail; drop it so the retry starts fresh.
            _drop_conv = _cr.wants_conversation_drop(todo_result) or (_zc_now and _zcr.enabled())   # TODO-level error too — a gate's redo directive sits on the todo, not a milestone (2026-09-06)
            if _drop_conv:
                try:
                    spec_id_for_drop = _resolve_spec_id_for_pool(session)
                    for _pid in (todo.get("project_ids") or []):
                        if not (spec_id_for_drop and _pid):
                            continue
                        _ws = _ws_pool.workspace_path(spec_id_for_drop, _pid)
                        _conv = os.path.join(_ws, ".git", "_squadcode_conversation.json")
                        try:
                            if os.path.isfile(_conv):
                                os.remove(_conv)
                                print(
                                    f"[pipeline-v2] dropped poisoned conversation "
                                    f"before retry — attempt {attempt} produced 0 "
                                    f"files for sid={sid[:12]} project={_pid[:14]}",
                                    flush=True,
                                )
                        except Exception as _rm_err:
                            print(
                                f"[pipeline-v2] failed to drop conversation "
                                f"(non-fatal — retry continues with poison): "
                                f"{type(_rm_err).__name__}: {_rm_err}",
                                flush=True,
                            )
                except Exception as _drop_err:
                    print(
                        f"[pipeline-v2] conversation-drop wrapper failed "
                        f"(non-fatal): {_drop_err}",
                        flush=True,
                    )
            from v2.agents.exhaustion_error import stash_last_real_error as _stash_re  # noqa: PLC0415
            _dag_real_err = _stash_re(_dag_real_err, idx, (todo_result or {}).get("error"), _classify_failure_cause)
            await _parallel_prepare_retry(session, todo_id, todo, prev_error=str((todo_result or {}).get("error") or ""),
                                          idx=idx, last_attempt_no=attempt, **_zcr.retry_kwargs(_zc_hist, _zc_now, todo_result))
    _zcr.finish(todo_result, _zc_hist, _zc_now, _pp.parked_kind(todo_result), _progress.lang_for(session))

    # ── Commit the result into the shared v2 blob (locked) ──────────
    async with _v2_state_lock(sid):
        v2 = _v2_data_from_session(session) or {}
        branches = _pairs_to_dict(v2.get("branches_per_project") or [])
        for ms in (todo_result.get("milestones") or []):
            if ms.get("ok") and ms.get("branch"):
                branches[ms["project_id"]] = ms["branch"]
        v2["branches_per_project"] = _dict_to_pairs(branches)
        v2.setdefault("completed_todos", []).append(todo_result)
        _manual.register(v2, todo_result)
        _v2_persist(sid, v2, session=session)

    # ── Not-ok todo ends 'failed' + NO push (2026-09-06 spec_274c27704); an
    # ok todo's branch is pushed for durability (same as the serial path).
    # Recover the real cause (empty final error → last attributable attempt
    # error) so the milestone ledger records it instead of a blind 'unknown'.
    # 2026-09-28: a todo PARKED awaiting the customer is NOT a failure — mirror the
    # serial path (_after_todo_pipeline_result_v2) and never mark it failed, so the
    # spec stays alive/awaiting and the customer's answer resumes the SAME todo.
    if not _pp.parked_kind(todo_result):
        from v2.agents.exhaustion_error import exhaustion_error as _exhaust_re  # noqa: PLC0415
        _dag_final_err = _exhaust_re((todo_result or {}).get("error"), (_dag_real_err or {}).get(str(idx)))
        _fc.dag_mark_todo_failed(todo_id, todo_result, error_override=_dag_final_err)
    if todo_result.get("ok") and todo_result.get("milestones"):
        try:
            _spec_id_push = _resolve_spec_id_for_pool(session)
            _projects_push = _sp._load_projects_json("projects") or {}
            _pushed: set[str] = set()
            for ms in todo_result.get("milestones") or []:
                _pid = ms.get("project_id") or ""
                _branch = (ms.get("branch") or "").strip()
                _ms_id = (ms.get("milestone_id") or "").strip()
                if not (_spec_id_push and _pid and _branch) or _pid in _pushed:
                    continue
                _pushed.add(_pid)
                try:
                    _ok_push, _err_push = await _lheavy_push_branch(
                        spec_id=_spec_id_push, project_id=_pid,
                        project=_projects_push.get(_pid) or {},
                        branch=_branch,
                    )
                    if _ok_push:
                        # ── 2026-05-23 zombie-fix durability layers ──
                        # Same three layers as the serial driver above:
                        # DB status flip + S3 manifest + remote branch.
                        # See the serial driver's identical block for the
                        # full rationale.
                        try:
                            _push_ws_path = _ws_pool.workspace_path(
                                _spec_id_push, _pid,
                            )
                            _push_head_sha = _ws_pool.head_sha(_push_ws_path) or ""
                        except Exception:
                            _push_head_sha = ""
                        # Layer 1: DB row
                        try:
                            from v2.spec import (
                                update_milestone_status as _ums_dag,  # noqa: PLC0415
                            )
                            if _ms_id:
                                _ums_dag(
                                    _ms_id,
                                    status="complete",
                                    pr_branch=_branch,
                                    commit_sha=_push_head_sha,
                                    error="",
                                )
                        except Exception as _mu_dag_err:
                            print(
                                f"[pipeline-v2] DAG post-push status flip "
                                f"failed for ms={_ms_id[:12]} (non-fatal): "
                                f"{_mu_dag_err}",
                                flush=True,
                            )
                        # Layer 2: S3 manifest
                        try:
                            from v2.orchestration.push_manifest import (
                                write_push_manifest as _wpm_dag,  # noqa: PLC0415
                            )
                            if _ms_id:
                                _wpm_dag(
                                    spec_id=_spec_id_push,
                                    project_id=_pid,
                                    milestone_id=_ms_id,
                                    branch=_branch,
                                    commit_sha=_push_head_sha,
                                )
                        except Exception as _mfst_dag_err:
                            print(
                                f"[pipeline-v2] DAG post-push manifest "
                                f"failed for ms={_ms_id[:12]} (non-fatal): "
                                f"{_mfst_dag_err}",
                                flush=True,
                            )
                    else:
                        print(
                            f"[pipeline-v2] DAG-parallel per-todo push "
                            f"failed (non-fatal) project={_pid[:14]}: "
                            f"{_err_push}",
                            flush=True,
                        )
                except Exception as _pe:
                    print(
                        f"[pipeline-v2] DAG-parallel per-todo push crashed "
                        f"(non-fatal) project={_pid[:14]}: {_pe}",
                        flush=True,
                    )
        except Exception as _pp_err:
            print(
                f"[pipeline-v2] DAG-parallel push block crashed "
                f"(non-fatal): {_pp_err}",
                flush=True,
            )

    # The todo's terminal emoji on its own message (✅/❌/✋/⏭️).
    await _todo_finished(session=session, spec=spec, todo=todo, idx=idx,
                         total=total, result=todo_result)

    # Per-todo customer summary (interleaves across chains — fine).
    # When reactions are on, suppress the success-path summary (the ✅
    # reaction on the todo announcement already conveys "step done"
    # and the final spec summary lists per-project PRs + files). Always
    # send for failure paths — failure detail has no reaction equivalent.
    try:
        if not (_todo_reactions_enabled() and todo_result.get("ok")):
            await _safe_send(
                wa_send, phone,
                _format_todo_preview_message(todo, todo_result, idx, total),
                channel, chat_id,
            )
    except Exception as _msg_err:
        print(
            f"[pipeline-v2] DAG-parallel per-todo summary send failed "
            f"(non-fatal): {_msg_err}",
            flush=True,
        )


def _zc_ws_paths(session: dict, todo: dict) -> list[str]:
    """The persistent workspace path of each of the todo's projects ([] when the
    pool is off or zero-change tracking is off). Never raises."""
    try:
        if not _zcr.tracking():
            return []
        spec_id = _resolve_spec_id_for_pool(session)
        return [_ws_pool.workspace_path(spec_id, pid) for pid in (todo.get("project_ids") or [])
                if spec_id and pid]
    except Exception as e:  # noqa: BLE001
        _v2_log().warning("pipeline_v2.zero_change_ws_lookup_failed", error=str(e)[:160])
        return []


async def _parallel_prepare_retry(
    session: dict, todo_id: str, todo: dict, prev_error: str = "",
    idx: int = -1, last_attempt_no: int = 0,
    zero_change_note: str = "", zero_change_mids: Optional[list] = None,
) -> None:
    """Between retry attempts: reset this todo's milestones to
    'planning' and roll its workspace(s) back to the last good remote
    state, so the next attempt starts clean. Never raises.

    2026-09-05 (spec_89e4290 todo 2, 3 redos 2 min apart): a project with
    NO pushed branch yet (first todo in it) used `reset_to_head`, which
    keeps the failed attempt's COMMIT — the retry then found the rejected
    work already on disk and produced 0 changes. Now the clone is discarded
    (`exclude_todo_id` = this todo, so its own heartbeat can't block the
    cleanup) and the executor re-clones from the project's local mirror."""
    # The serial driver persists `auto_retry_count[idx]` before ITS re-kickoff;
    # the DAG driver never did — every reader saw attempt 1 (2026-09-06 R-c).
    _cr.record_retry_attempt(session, idx, last_attempt_no)
    try:
        from v2.spec import (  # noqa: PLC0415
            list_milestones_for_todo as _lmt,
        )
        from v2.spec import (
            update_milestone_status as _ums,
        )
        for m in _lmt(todo_id) or []:
            if (m.get("status") or "").lower() in {"complete", "failed"}:
                try:
                    _ums(m["id"], status="planning", error="")
                except Exception as _ms_err:
                    print(
                        f"[pipeline-v2] DAG-parallel retry milestone-reset "
                        f"failed mid={m.get('id', '?')[:12]}: {_ms_err}",
                        flush=True,
                    )
            _cr.mark_contract_redo_replan(m.get("id") or "", prev_error)   # re-plan on a contract redo
            if zero_change_note and (m.get("id") in (zero_change_mids or [])
                                     or (not zero_change_mids and (m.get("status") or "").lower() != "complete")):
                _zcr.mark_replan(m.get("id") or "", zero_change_note)   # 0 files → re-plan with the evidence
    except Exception as _imp_err:
        print(
            f"[pipeline-v2] DAG-parallel retry milestone-reset import "
            f"failed: {_imp_err}",
            flush=True,
        )
    try:
        spec_id = _resolve_spec_id_for_pool(session)
        if not spec_id:
            return
        v2 = _v2_data_from_session(session) or {}
        branches = _pairs_to_dict(v2.get("branches_per_project") or [])
        projects = _sp._load_projects_json("projects") or {}
        for pid in (todo.get("project_ids") or []):
            if not pid:
                continue
            branch = (branches.get(pid) or "").strip()
            if branch:
                # Rebuild from the remote branch — recovers all earlier
                # todos' pushed work, drops this attempt's local commits.
                await _lheavy_ensure_workspace(
                    spec_id=spec_id, project_id=pid,
                    project=projects.get(pid) or {},
                    branch=branch, force=True,
                )
            else:
                await asyncio.to_thread(_ws_pool.cleanup_workspace, spec_id, pid, exclude_todo_id=todo_id)
    except Exception as _rs_err:
        print(
            f"[pipeline-v2] DAG-parallel retry workspace reset failed "
            f"(non-fatal): {_rs_err}",
            flush=True,
        )


# ═════════════════════════════════════════════════════════════════════
# Per-todo loop body
# ═════════════════════════════════════════════════════════════════════


async def _kickoff_todo_v2(
    *,
    session: dict,
    spec: dict,
    idx: int,
    feedback: str,
    wa_send: Callable,
) -> None:
    """Run todo at index `idx` end-to-end (analyze + plan + execute
    across all its projects), then park for preview approval or
    advance to rollup.

    Called once on entry by `run_per_todo_pipeline_serial_v2` for
    todo 0, then by `on_preview_reply_v2` for each subsequent todo
    when the user approves.

    Thin wrapper around `_kickoff_todo_v2_impl` that enforces
    session-level dedup (047). Two layers of protection:

      1. ContextVar `_KICKOFF_IN_PROGRESS_SIDS` — detects legitimate
         same-async-stack re-entry (the recursive kickoff for the
         next idx when a todo vanishes / has no executable milestones
         / advances). The outermost call holds the DB lock; nested
         calls run inside it without touching the DB.

      2. DB lock on `v2_sessions.kickoff_lock` — cross-container
         and cross-task dedup. Atomic UPDATE...RETURNING with a
         30-min stale TTL (heartbeated every 30s by v2/heartbeat.py).
         Loser logs + returns silently — the live holder is already
         doing the work.

    Permanent fix for the 2026-05-17 SCORM 5/5 incident: same todo
    posted both "✅ Done" and "hit a snag — retrying" because two
    `_kickoff_todo_v2` calls ran in parallel across containers. The
    morning's milestone-claim fix (044) only protected milestones —
    not the pre-milestone analyzer + planner stages.
    """
    sid = session["id"]
    if _pp.todo_waiting_on_customer(sid, idx):   # its question is still open (shown or queued)
        _v2_log().info("pipeline_v2.kickoff_skipped_waiting_on_customer", session_id=sid[:14], idx=idx)
        return

    _active_sids = _KICKOFF_IN_PROGRESS_SIDS.get()
    _is_outermost = sid not in _active_sids
    _ctx_token = None

    if _is_outermost:
        from job_queue import durable_hooks as _dqh  # noqa: PLC0415
        if _dqh.route_todo(session, spec, idx, feedback):
            return  # week-3 phase 2: enqueued — the worker runs it as a durable job
        from v2.heartbeat import try_acquire_session_kickoff  # noqa: PLC0415
        if not try_acquire_session_kickoff(sid):
            # Another container holds a live claim on this session.
            # Don't render anything to the customer — the live holder
            # will. Just log and bail.
            print(
                f"[pipeline-v2] kickoff dup-suppressed sid={sid[:12]} "
                f"idx={idx} — another container holds the session lock",
                flush=True,
            )
            return
        _ctx_token = _KICKOFF_IN_PROGRESS_SIDS.set(_active_sids | {sid})
        _dqh.shadow_todo(session, idx)  # week-3 phase 1 (no-op unless shadow)

    # ── Cross-model retry escalation (the cocktail) ── each invocation
    # resolves its chain rung from the persisted per-todo attempt count
    # (attempt N → rung N-1); `_get_litellm_model` reads the var, so a
    # retry runs on a DIFFERENT model — three independent shots. Nested
    # kickoffs re-set at their own top. Kill switch: SQ_CROSS_MODEL_RETRY.
    # judge_routing (flag, OFF) fires a SHADOW verdict per retry: would a
    # cheap judge have approved this escalation? (measure → wire → flip)
    _rp_token = None
    try:
        from claude_runner import _retry_priority_var  # noqa: PLC0415
        _v2_for_rp = _v2_data_from_session(session) or {}
        _attempt_no = int(
            (_v2_for_rp.get("auto_retry_count") or {}).get(str(idx), 1) or 1
        )
        _rp_token = _retry_priority_var.set(max(0, _attempt_no - 1))
        from v2.orchestration import judge_routing as _jr  # noqa: PLC0415
        _jr.fire(spec_id=spec.get("id", "") or "", session_id=sid,
                 tenant_id=session.get("tenant_id", "") or "",
                 idx=idx, attempt_no=_attempt_no)
    except Exception as _rp_err:
        print(f"[pipeline-v2] cross-model retry-priority set failed "
              f"(non-fatal — retry runs on primary): {_rp_err}", flush=True)

    try:
        await _kickoff_todo_v2_impl(
            session=session, spec=spec, idx=idx,
            feedback=feedback, wa_send=wa_send,
        )
    finally:
        if _rp_token is not None:
            try:
                from claude_runner import (  # noqa: PLC0415
                    _retry_priority_var as _rp_var_reset,
                )
                _rp_var_reset.reset(_rp_token)
            except (ValueError, LookupError):
                pass
        if _is_outermost:
            if _ctx_token is not None:
                try:
                    _KICKOFF_IN_PROGRESS_SIDS.reset(_ctx_token)
                except (ValueError, LookupError):
                    pass
            try:
                from v2.heartbeat import release_session_kickoff  # noqa: PLC0415
                release_session_kickoff(sid)
            except Exception as _rel_err:
                print(
                    f"[pipeline-v2] release_session_kickoff failed for "
                    f"sid={sid[:12]}: {_rel_err}",
                    flush=True,
                )


async def _kickoff_todo_v2_impl(
    *,
    session: dict,
    spec: dict,
    idx: int,
    feedback: str,
    wa_send: Callable,
) -> None:
    """Internal body of `_kickoff_todo_v2`. Don't call directly —
    callers must go through the wrapper so the session-level dedup
    lock (047) is enforced. Recursive kickoffs from within this body
    (vanished todo / no-executable-milestones / idx-advance) call
    the wrapper; the ContextVar in the wrapper short-circuits the
    DB lock for legitimate same-stack re-entry.
    """
    sid = session["id"]
    phone = session["phone"]
    channel = session.get("channel", "web") or "web"
    chat_id = session.get("chat_id", phone) or phone

    # ── Cancel gate at todo boundary (2026-05-16) ───────────────────
    # If the customer cancelled (or admin force-closed) between todos,
    # halt here BEFORE pulling the next todo + analyzer + planner. Use
    # force_refresh so the cancel is seen within ms of the DB update,
    # not after the 2s cache TTL.
    from v2.cancellation import (  # noqa: PLC0415
        OperationCancelled as _OpCancelled_kt,
    )
    from v2.cancellation import (
        cascade_cancel_to_milestones as _cascade_cancel,
    )
    from v2.cancellation import (
        check_cancelled as _check_cancelled_kt,
    )
    try:
        _spec_id_for_cancel_kt = (
            (session.get("data") or {}).get("spec_id")
            or spec.get("id", "")
            or ""
        )
        _check_cancelled_kt(
            sid, why=f"pipeline_v2.kickoff_todo:idx={idx}",
            force_refresh=True,
            spec_id=_spec_id_for_cancel_kt,
            tenant_id=session.get("tenant_id", "") or "",
        )
    except _OpCancelled_kt as _kt_cancel:
        # Mark every remaining milestone in this spec cancelled so the
        # admin panel + cost rollups + recovery agent all see truth.
        _v2_for_spec = _v2_data_from_session(session) or {}
        _spec_id_cancel = (
            (session.get("data") or {}).get("spec_id")
            or _v2_for_spec.get("spec_id")
            or ""
        )
        _cascade_cancel(_spec_id_cancel, reason=f"session_state={_kt_cancel.state}")
        await _safe_send(wa_send, phone, _progress.say(session, "cancelled_before", idx=idx),
                         channel, chat_id)
        return

    v2 = _v2_data_from_session(session)
    if not v2:
        print(
            f"[pipeline-v2] _kickoff_todo_v2: missing v2 state for sid={sid[:12]} — "
            f"refusing to run",
            flush=True,
        )
        return
    total = int(v2.get("total", 0))
    if idx >= total:
        # Past the last todo — finalize.
        await _finalize_per_todo_pipeline_v2(session=session, wa_send=wa_send)
        return

    todo_id = v2["todo_ids"][idx]
    from v2.spec import list_milestones_for_todo  # noqa: PLC0415
    todo = _get_todo(todo_id) or {}
    if not todo:
        print(
            f"[pipeline-v2] todo {todo_id[:12]} vanished — skipping",
            flush=True,
        )
        # Mark as a failed todo and move on so the chain doesn't stall.
        v2.setdefault("completed_todos", []).append({
            "todo_id":    todo_id,
            "ok":         False,
            "milestones": [],
            "error":      "todo vanished from DB",
            # Phase 2 hardening (2026-05-14): stamp idx + attempt_no on
            # EVERY completed_todos entry. Without this, the retry
            # handler's "pop the latest if it matches this idx" check
            # silently no-ops → entries pile up → rollup double-counts.
            "idx":         idx,
            "attempt_no":  1,
        })
        # Phase 4 v1: advance through DAG layers in topological order
        # when a DAG is present. Falls back to idx+1 when no DAG.
        _next_idx = _next_idx_from_dag(v2, idx)
        v2["todo_idx"] = _next_idx if _next_idx is not None else (idx + 1)
        _v2_persist(sid, v2, session=session)
        if _next_idx is None:
            await _finalize_per_todo_pipeline_v2(session=session, wa_send=wa_send)
            return
        await _kickoff_todo_v2(
            session=session, spec=spec, idx=_next_idx, feedback="", wa_send=wa_send,
        )
        return

    milestones = list_milestones_for_todo(todo_id) or []
    # Filter out milestones that are already terminal (e.g. cancelled
    # before this todo started, or marked no_diff by the planner).
    pending_milestones = [
        m for m in milestones
        if (m.get("status") or "").lower() not in {"complete", "skipped", "cancelled", "failed"}
    ]
    # Per-todo messages: any earlier todo still showing ⚙️/🧪 whose result is
    # recorded gets its terminal emoji before this todo's message appears.
    await _tm.close_out(session, spec.get("id", "") or "", v2.get("todo_ids") or [],
                        v2.get("completed_todos") or [], exclude_idx=idx, total=total)
    if not pending_milestones:
        # Nothing to do for this todo — log it and move on.
        v2.setdefault("completed_todos", []).append({
            "todo_id":    todo_id,
            "ok":         True,
            "milestones": [],
            "note":       "no executable milestones",
            # Phase 2 hardening (2026-05-14): always stamp idx + attempt_no.
            "idx":         idx,
            "attempt_no":  1,
        })
        await _todo_finished(session=session, spec=spec, todo=todo, idx=idx,
                             total=total, result=v2["completed_todos"][-1])
        # Phase 4 v1: DAG-aware advancement.
        _next_idx = _next_idx_from_dag(v2, idx)
        v2["todo_idx"] = _next_idx if _next_idx is not None else (idx + 1)
        _v2_persist(sid, v2, session=session)
        if _next_idx is None:
            await _finalize_per_todo_pipeline_v2(session=session, wa_send=wa_send)
            return
        await _kickoff_todo_v2(
            session=session, spec=spec, idx=_next_idx, feedback="", wa_send=wa_send,
        )
        return

    # Header for this todo.
    todo_desc = _strip_internal_ids(_manual.step_title(todo)) or todo_id  # never cut mid-sentence
    project_count = len({m.get("project_id", "") for m in pending_milestones if m.get("project_id")})
    await _todo_started(
        wa_send, session=session, spec=spec, todo=todo, idx=idx, total=total,
        legacy_text=(
            f"\n═════ Todo {idx + 1}/{total}: *{todo_desc}* ═════\n"
            f"🔍 Analyzing across {project_count} project"
            f"{'s' if project_count != 1 else ''}..."
        ),
    )

    # Run the todo's full pipeline.
    branches_dict = __import__("v2.followup_pr_reads", fromlist=["_"]).seed_v2(session, v2, "serial_todo")  # F2: re-seeded after a retry rebuild (identity otherwise)
    last_touch_dict = _pairs_to_dict(v2.get("last_touch_per_project") or [])
    todo_result = await _run_one_todo_full_pipeline_v2(
        session=session,
        spec=spec,
        todo=todo,
        todo_idx=idx,
        total=total,
        pending_milestones=pending_milestones,
        branches_per_project=branches_dict,
        last_touch_per_project=last_touch_dict,
        completed_todos=list(v2.get("completed_todos") or []),
        feedback=feedback,
        wa_send=wa_send,
    )

    # Update v2 state with the new branches and the completed todo result.
    # Use list-of-pairs for branches_per_project so deep-merge replaces
    # wholesale on revise (see _v2_persist docstring).
    new_branches = dict(branches_dict)
    for ms_result in todo_result.get("milestones") or []:
        if ms_result.get("ok") and ms_result.get("branch"):
            new_branches[ms_result["project_id"]] = ms_result["branch"]
    v2["branches_per_project"] = _dict_to_pairs(new_branches)
    # Stamp idx + attempt on every completed_todos entry. Without idx,
    # the retry handler's "pop-the-latest-if-it-matches-this-idx" check
    # (line ~1193) fails to find a match → entries pile up across retries
    # → rollup double-counts. Without attempt_no, ops can't tell which
    # try a given entry corresponds to.
    _v2_pre = _v2_data_from_session(session)
    _retries = (_v2_pre.get("auto_retry_count") or {})
    _attempt_no = int(_retries.get(str(idx), 1) or 1)
    todo_result = {**todo_result, "idx": idx, "attempt_no": _attempt_no}
    v2.setdefault("completed_todos", []).append(todo_result)
    v2["todo_idx"] = idx  # stays at idx — advance happens after preview approval
    _v2_persist(sid, v2, session=session)

    # The todo's emoji: ✅ / ✋ now; ❌ once its retries are spent (close-out).
    if todo_result.get("ok") or _pp.parked_kind(todo_result) or todo_result.get("manual_step"):
        await _todo_finished(session=session, spec=spec, todo=todo, idx=idx,
                             total=total, result=todo_result)

    # Park or advance based on outcome.
    await _after_todo_pipeline_result_v2(
        session=session,
        spec=spec,
        todo=todo,
        todo_result=todo_result,
        idx=idx,
        total=total,
        wa_send=wa_send,
    )


async def _run_one_todo_full_pipeline_v2(
    *,
    session: dict,
    spec: dict,
    todo: dict,
    todo_idx: int,
    total: int,
    pending_milestones: list[dict],
    branches_per_project: dict[str, str],
    last_touch_per_project: dict[str, int],
    completed_todos: list[dict],
    feedback: str,
    wa_send: Callable,
) -> dict:
    """Run analyze + plan + execute for ONE todo, parallel across projects.

    Returns:
      {
        "todo_id":    str,
        "ok":         bool,        # True iff every milestone succeeded
        "milestones": [milestone_result, ...],
      }

    Each milestone_result has the per-project outcome (branch, pr_url,
    files_changed, etc.).
    """
    sid = session["id"]
    phone = session["phone"]
    channel = session.get("channel", "web") or "web"
    chat_id = session.get("chat_id", phone) or phone
    todo_id = todo.get("id") or ""
    tenant_id = session.get("tenant_id", "") or ""

    # ── 1) Single analysis for this todo ────────────────────────────
    # _analyze_todo is per-todo (it picks a primary project by URL/order
    # and uses the others as context). Augment user_message with a
    # synthesized "Previous todos in this spec" block when we have
    # completed_todos history, so the analyzer is aware of prior work.
    base_user_message = (spec.get("user_message") or "").strip()
    history_block = _build_prior_todos_context(completed_todos)
    if feedback:
        # Revise feedback is appended on top of base + history so the
        # analyzer sees both the original ask and the customer's
        # corrective guidance.
        analyzer_user_message = (
            f"{base_user_message}\n\n{history_block}\n\n"
            f"## User revise feedback (correction on the prior attempt)\n"
            f"{feedback.strip()}"
        ).strip()
    else:
        analyzer_user_message = (
            f"{base_user_message}\n\n{history_block}".strip()
            if history_block else base_user_message
        )

    all_projects = _sp._load_projects_json("projects") or {}

    # ── 2026-05-24 Atlas freshness gate REVERTED ─────────────────────
    # The gate (originally added at 2c40189) caused a cascade of
    # customer-visible damage today: per-todo invocation race-
    # conditioned with DAG-parallel todos sending duplicate "🔍
    # Refreshing…" messages; the get_meta indexer bug (separately
    # fixed in 6167672) made every gate-triggered re-index go FULL;
    # the LLM provider creds bug (separately fixed in 0ce7e85) made
    # post-refresh analyzer hangs masquerade as gate failures.
    #
    # Removed from the hot path. Pipeline now behaves as it did before
    # this gate was introduced — analyzer reads whatever Atlas has at
    # query time (possibly stale; the inject-and-re-analyze handler
    # from 94df240 catches the resulting symptom). The longer-term
    # fix for stale-Atlas is the GitHub push-webhook → re-index
    # queue, NOT a synchronous gate in the customer's spec hot path.

    # Merge analysis+planning (cost lever, flag-gated, single-project only):
    # skip the separate analysis LLM call and let the planner do the analysis
    # reasoning in ITS OWN loop — kills the duplicate ~27K context + DB
    # round-trip. Default OFF ⇒ identical legacy behaviour.
    from v2.orchestration import merge_analysis_planning as _map
    _merged_ap = _map.should_merge(pending_milestones, tenant_id)
    try:
        if _merged_ap:
            analysis_result = _map.synthetic_skipped_analysis()
        else:
            analysis_result = await _sp._analyze_todo(
                session=session,
                todo=todo,
                all_projects=all_projects,
                tenant_id=tenant_id,
                wa_send=wa_send,
                user_message=analyzer_user_message,
            )
        # Persist analysis onto the todo row so _read_todo_analysis
        # downstream (used by _plan_milestone and _run_one_serial_todo)
        # picks it up.
        # ── 2026-05-18 (Phase E: E12) ──
        # Pre-fix: persist failure was logged-and-continue. Downstream
        # `_plan_milestone` then called `_read_todo_analysis` which
        # returned nothing/stale → planner made up plans without
        # analysis grounding → wrong/incomplete plans shipped → customer
        # saw incorrect code in the PR. Now: fail the whole todo loudly
        # so the analysis cost isn't wasted on bad plans. The retry
        # loop above will re-do analysis with the same model.
        try:
            _sp._write_todo_analysis(todo_id, analysis_result)
        except Exception as _wa_err:
            print(
                f"[pipeline-v2] _write_todo_analysis FAILED for "
                f"{todo_id[:12]}: {_wa_err} — failing todo so planner "
                f"doesn't run on stale/empty analysis",
                flush=True,
            )
            return {
                "todo_id":    todo_id,
                "ok":         False,
                "milestones": [
                    _ms_failure_dict(
                        m, all_projects,
                        error=(
                            f"analysis_persist_failed: "
                            f"{type(_wa_err).__name__}: {str(_wa_err)[:200]}"
                        ),
                    )
                    for m in pending_milestones
                ],
            }
    except BaseException as _an_err:
        print(
            f"[pipeline-v2] _analyze_todo crashed for todo={todo_id[:12]}: {_an_err!r}",
            flush=True,
        )
        # Whole-todo failure — every milestone fails as analysis_failed.
        return {
            "todo_id":    todo_id,
            "ok":         False,
            "milestones": [
                _ms_failure_dict(
                    m, all_projects,
                    error=f"analysis_failed: {type(_an_err).__name__}: {str(_an_err)[:200]}",
                )
                for m in pending_milestones
            ],
        }

    # ── Analysis hard-stop (2026-05-20) ─────────────────────────────
    # If analysis FAILED — empty output, GATE-1 blocked, or every
    # model in the chain exhausted — do NOT fall through to planning.
    # The planner is not a diagnostician: handed no analysis it
    # fabricates a root cause and ships a clean non-fix (PR #80 —
    # "`error` is a reserved identifier", which is false; PR #79 —
    # planned on a tool-tag-corrupted analysis). Fail the whole todo
    # here with the concrete reason so the customer sees why, instead
    # of getting a confident wrong PR.
    if not analysis_result.get("ok"):
        _an_err = (analysis_result.get("error") or "").strip() or (
            "analysis produced no usable diagnosis"
        )
        print(
            f"[pipeline-v2] analysis FAILED for todo={todo_id[:12]} — "
            f"hard-stop, NOT planning: {_an_err[:200]}",
            flush=True,
        )
        return {
            "todo_id":    todo_id,
            "ok":         False,
            "error":      f"analysis_failed: {_an_err}",
            "milestones": [
                _ms_failure_dict(
                    m, all_projects,
                    error=f"analysis_failed: {_an_err}",
                )
                for m in pending_milestones
            ],
        }

    # ── 2) Parallel plan + execute across this todo's projects ──────
    # is_last_for_project is True iff this todo is the LAST one in
    # the spec to touch this project. The legacy executor uses that
    # flag to decide whether to open a PR (last) or just push the
    # branch for the next todo to build on (not-last).
    #
    # 2026-09-30 (OOM-wedge fix): each _run_one_todo_one_project_v2
    # plans+executes on one project — clone + build + PR — a HEAVY
    # branch. Fan-out here is per-project within one todo; the
    # memory-aware governor caps/serializes it under RAM pressure and
    # fails open on a bounded timeout. OFF/unreadable-memory → old
    # unbounded behavior.
    from v2.parallel_governor import MemoryGovernor  # noqa: PLC0415

    _ms_gov = MemoryGovernor(cap=len(pending_milestones), name="todo_project")

    async def _run_one_ms_governed(**_kw):
        async with _ms_gov.admit():
            return await __import__("reliability.deploy_drain", fromlist=["_"]).drained(_run_one_todo_one_project_v2, **_kw)  # noqa: E501 — deploy-drain

    ms_tasks = [
        _run_one_ms_governed(
            session=session,
            spec=spec,
            todo=todo,
            milestone=m,
            project=(all_projects.get(m.get("project_id", "")) or {}),
            prev_branch=branches_per_project.get(m.get("project_id", ""), ""),
            todo_idx=todo_idx,
            total=total,
            is_last_for_project=(
                todo_idx == last_touch_per_project.get(m.get("project_id", ""), -1)
            ),
            wa_send=wa_send,
            merged_analysis=_merged_ap, prior_todos_context=(history_block if _merged_ap else ""),
            feedback=feedback,
            branches_per_project=branches_per_project,
            all_projects=all_projects,
        )
        for m in pending_milestones
    ]
    raw = await asyncio.gather(*ms_tasks, return_exceptions=True)

    milestones_out: list[dict] = []
    for m, result in zip(pending_milestones, raw):
        if isinstance(result, BaseException):
            print(
                f"[pipeline-v2] milestone {m.get('id', '?')[:12]} crashed: {result!r}",
                flush=True,
            )
            milestones_out.append(_ms_failure_dict(
                m, all_projects,
                error=f"milestone_failed: {type(result).__name__}: {str(result)[:200]}",
            ))
        else:
            milestones_out.append(result)

    # ── Observation no-op reclassify (founder 2026-10-16, spec_4d02c952) ──────
    # A milestone that hard-failed with a TRUE empty plan but merely DESCRIBES
    # already-correct behavior (e.g. "the MCP server currently returns 401 +
    # WWW-Authenticate on an unauthenticated GET" — correct, nothing to change) must
    # NOT render as "⚠️ did not fully succeed". A CONSERVATIVE LLM judge flips ONLY a
    # confident observation → benign no-change; a real missed change stays
    # VISIBLE (the 2026-09-28 rule). Runs before todo_ok (per-todo msg + spec state
    # read benign). ; best-effort, never raises.
    try:
        from v2 import planner_block_noop as _pbn  # noqa: PLC0415
        if any(_pbn.is_candidate(_m) for _m in milestones_out):
            _n_pbn = await _pbn.reclassify_observation_noops(
                pending_milestones, milestones_out, _pbn.build_brain_call_llm())
            if _n_pbn:
                _v2_log().info("planner_block_noop.reclassified", count=_n_pbn)
    except Exception as _pbn_err:  # noqa: BLE001
        _v2_log().debug("planner_block_noop skipped: %s", type(_pbn_err).__name__)

    _manual_hit = _manual.stamp_manual_milestones(todo, milestones_out)  # 2026-10-21: settings outside the code
    todo_ok = all(m.get("ok") for m in milestones_out) if milestones_out else False
    await _ta.verifying_if_changed(session, spec, todo, todo_idx, total, milestones_out)
    # ── 2026-05-18 fix (spec_f8daeff87e9e4fea) ──
    # Aggregate failed-milestone errors into a top-level `error` so
    # downstream `_classify_failure_cause` actually sees them. Pre-fix
    # this returned only `ok/milestones` — cascade-abort read
    # todo_result.error which was always empty for plan-time failures,
    # classified them as "unknown", skipped the abort, and the spec
    # burned the per-spec retry budget on a real auth/clone issue.
    todo_err = "" if todo_ok else " | ".join(
        (m.get("error") or "").strip()[:300]
        for m in milestones_out
        if not m.get("ok") and m.get("error")
    )
    # Legacy per-todo ✅/❌ stage reaction (per-todo-messages off only —
    # with it on, the drivers set the todo's terminal emoji after retries).
    await _ta.legacy_final_reaction(session, spec, todo_idx, todo_ok)

    # ── red→green shadow probe — single common per-todo success point ──────
    # Fires for EVERY path (serial, L-heavy, DAG-parallel). The old call site
    # in _run_one_todo_parallel_v2 passed session["id"] as the workspace key,
    # but workspace_path() wants the SPEC id — so it resolved a nonexistent
    # path and skipped silently (0 telemetry all week). Pass the spec id; the
    # workspace still exists at todo success (before finalize cleanup). The
    # probe is shadow + fully isolated (try/except, never touches result/tree).
    if todo_ok:
        try:
            _schedule_shadow_redgreen(
                spec, todo,
                {"ok": True, "milestones": milestones_out},
                spec.get("id", "") or "", todo_idx,
            )
        except Exception:
            pass
    return {
        "todo_id":    todo_id,
        "ok":         todo_ok,
        "error":      todo_err,
        "milestones": milestones_out, "manual_step": _manual_hit,  # manual -> no retry
    }


async def _run_one_todo_one_project_v2(
    *,
    session: dict,
    spec: dict,
    todo: dict,
    milestone: dict,
    project: dict,
    prev_branch: str,
    todo_idx: int,
    total: int,
    is_last_for_project: bool,
    wa_send: Callable,
    merged_analysis: bool = False, prior_todos_context: str = "",
    feedback: str = "",
    branches_per_project: dict | None = None,
    all_projects: dict | None = None,
) -> dict:
    """Sequential plan + execute for ONE milestone in ONE project.

    Analysis already ran once for the todo (covers all its projects);
    here we plan and execute. `prev_branch` is the per-project branch
    tracker — execution branches from this so todo N+1 sees todo N's
    commits in the same project.

    Returns a milestone_result dict.
    """
    phone = session["phone"]
    pname = project.get("name") or milestone.get("project_id", "?")

    # ── Honor cancellation BEFORE spending any tokens ───────────────
    # (2026-05-16 incident fix). Without this the customer presses ❌,
    # the DB row flips to state='cancelled', but the in-flight planner
    # + executor for this milestone keep burning Bedrock until they
    # finish naturally — sometimes opening PRs the customer no longer
    # wants. The check is cheap (in-process 2s TTL cache).
    from v2.cancellation import (  # noqa: PLC0415
        OperationCancelled as _OpCancelled,
    )
    from v2.cancellation import (
        check_cancelled as _check_cancelled,
    )
    try:
        _spec_id_for_cancel_ms = (
            (session.get("data") or {}).get("spec_id")
            or spec.get("id", "")
            or ""
        )
        _check_cancelled(
            session.get("id", ""),
            why=f"pipeline_v2._run_one_todo_one_project_v2:{pname}",
            spec_id=_spec_id_for_cancel_ms,
            tenant_id=session.get("tenant_id", "") or "",
        )
    except _OpCancelled:
        # Surface a cancelled-shaped milestone result so the rollup is
        # honest (this milestone didn't run because the customer cancelled).
        #
        # D3 (2026-07-10, zero-zombie Phase-0 #4): pre-fix this early
        # return wrote NO milestone status — the row stayed in
        # 'planning'/'executing' with whatever claim it held, i.e. the
        # zombie shape. Land it in 'cancelled', guarded on the CURRENT
        # status so we never stomp what the cancel cascade (or another
        # terminal write) already wrote.
        try:
            _cur_st = ((_sp.get_milestone(milestone["id"]) or {})
                       .get("status") or "").lower()
            if _cur_st in ("planning", "executing"):
                from v2.spec import (  # noqa: PLC0415
                    update_milestone_status as _ums_cx,
                )
                _ums_cx(
                    milestone["id"], status="cancelled",
                    error="spec cancelled before milestone ran",
                )
        except Exception as _cx_err:
            _v2_log().warning(
                "pipeline_v2.cancel_status_write_failed",
                milestone_id=milestone.get("id", ""),
                error=str(_cx_err)[:200],
            )
        return {
            "ok":            False,
            "milestone_id":  milestone["id"],
            "todo_id":       todo.get("id", ""),
            "project_id":    milestone.get("project_id", ""),
            "project_name":  pname,
            "branch":        prev_branch,
            "preview_url":   "",
            "files_changed": [],
            "diff_stat":     "",
            "error":         "cancelled_by_user",
            "cancelled":     True,
        }

    # ── Claim this milestone for this container BEFORE any LLM work
    # (2026-05-16 incident fix). Pre-fix: pipeline_v2 NEVER called
    # `claim_milestone`; the recovery agent's stranded-milestone scan
    # treated live work as orphaned (claim_fingerprint=NULL satisfies
    # the WHERE clause) and double-fired the same todo from a different
    # task. Customer transcript at 1:12 showed "Running Backend v1 —
    # todo 1/10" repeating right after a parallel execution of todo 2.
    # Claim+heartbeat must run in EVERY hot path that touches a
    # milestone — claiming here covers both plan and execute legs.
    try:
        from v2.heartbeat import claim_milestone as _claim_v2  # noqa: PLC0415
        _claim_v2(milestone["id"])
    except Exception as _claim_err:
        print(
            f"[pipeline-v2] claim_milestone({milestone['id'][:14]}) failed "
            f"(non-fatal — recovery may re-fire): {_claim_err}",
            flush=True,
        )

    # ── 2a) Plan the milestone ──────────────────────────────────────
    # Stage reaction (🗺️) on the per-todo announcement. Fires per
    # project in a fan-out — Slack/WA reactions are idempotent on
    # (message, emoji, sender) so a second hit is a no-op. Best-effort.
    await _react_to_todo(
        spec_id=spec.get("id", "") or "",
        todo_idx=todo_idx,
        stage="planning",
        phone=phone,
        channel=session.get("channel", "web") or "web",
        chat_id=session.get("chat_id", phone) or phone,
    )
    user_message = _pg_rules(_pp.with_prior_context(spec.get("user_message") or "", prior_todos_context))
    if feedback:   # a redo directive re-plans the change it names
        user_message = f"{user_message}\n\n## Corrective directive from the previous attempt (binding)\n{feedback.strip()}".strip()
    # ── Retry cost levers ── attempt 2 with a sound prior plan REUSES it;
    # re-plans stay cheap unless the plan ITSELF failed (planning_deescalation).
    _reused_plan, _attempt_rrp = None, 1
    try:
        from v2.agents import plan_reuse_guard as _prg  # noqa: PLC0415
        _attempt_rrp = _cr.enforcement_attempt_no(session, {}, todo_idx, _v2_data_from_session)   # ONE reader — DAG + serial agree (R-c)
        _reused_plan = _prg.reused_plan_for(
            milestone, _attempt_rrp, session.get("tenant_id", "") or "")
        if _reused_plan is not None:
            print(
                f"[pipeline-v2] retry_reuse_plan: reused prior plan "
                f"mid={milestone.get('id', '?')[:12]} attempt={_attempt_rrp} "
                f"— skipped escalated re-plan", flush=True)
    except Exception:  # noqa: BLE001
        _reused_plan = None
    try:
        if _reused_plan is not None:
            plan_result = _reused_plan
        else:
            from v2.orchestration import planning_deescalation as _pd  # noqa: PLC0415
            _pd_tok = _pd.set_for_attempt(_attempt_rrp, milestone.get("plan") or "")
            try:
                plan_result = await __import__("v2.followup_pr_reads", fromlist=["_"]).scoped(_sp._plan_milestone(  # F2: same-PR follow-up reads the PR head
                    session=session,
                    milestone=milestone,
                    todo=todo,
                    project=project,
                    wa_send=wa_send,
                    user_message=user_message,
                    merged_analysis=merged_analysis,
                    sibling_branches=branches_per_project,
                    all_projects=all_projects,
                ), session, [milestone.get("project_id", "") or ""])
            finally:
                _pd.reset(_pd_tok)
    except BaseException as _p_err:
        print(
            f"[pipeline-v2] _plan_milestone crashed "
            f"mid={milestone.get('id', '?')[:12]} project={pname}: {_p_err!r}",
            flush=True)
        return _ms_failure_dict(
            milestone, {project.get("id", ""): project} if project else {},
            error=f"plan_crashed: {type(_p_err).__name__}: {str(_p_err)[:200]}",
        )

    # HARD answerability gate (2026-09-11, spec_ad2f27bd): if the planner wants
    # to ASK the customer for something ALREADY in their request, inject the
    # answer + re-plan ONCE instead of asking. Only on a fresh plan (never a
    # reused one); bounded + fail-safe inside the helper. The derivation below
    # then runs on the (possibly re-planned) result.
    if _reused_plan is None and bool(plan_result.get("ask_user")):
        plan_result = await _apply_answerability_gate(
            spec=spec, session=session, milestone=milestone, todo=todo,
            project=project, wa_send=wa_send, user_message=user_message,
            merged_analysis=merged_analysis, attempt_rrp=_attempt_rrp,
            plan_result=plan_result)

    # Persist the plan onto the milestone row (so executor + downstream
    # readers see the plan_text via ms.get("plan")).
    plan_text = plan_result.get("plan_text") or ""
    plan_error = plan_result.get("error") or ""
    no_diff = bool(plan_result.get("no_diff"))
    no_diff_reason = plan_result.get("no_diff_reason") or ""
    ask_user = bool(plan_result.get("ask_user"))
    ask_user_question = plan_result.get("ask_user_question") or ""
    blocked = bool(plan_result.get("blocked"))
    blocked_reason = plan_result.get("blocked_reason") or ""

    try:
        _sp._write_milestone_plan(
            milestone["id"], plan_text, plan_error,
            no_diff=no_diff, no_diff_reason=no_diff_reason,
            ask_user=ask_user, ask_user_question=ask_user_question,
            blocked=blocked, blocked_reason=blocked_reason,
        )
    except Exception as _wp_err:
        print(
            f"[pipeline-v2] _write_milestone_plan failed mid="
            f"{milestone.get('id', '?')[:12]}: {_wp_err}",
            flush=True,
        )

    # If plan was a hard failure (error/blocked), don't execute — UNLESS the
    # planner also produced a clarification question (ask_user). A pending
    # question must be DELIVERED to the customer (park_and_ask below), never
    # silently failed. 2026-09-11 (spec_a2dbfe1c): a milestone came back
    # blocked AND ask_user; this early-return fired first, so the question was
    # written onto the row but never sent — the customer was never asked and
    # the spec died. ask_user takes precedence over blocked.
    if (plan_error or blocked) and not ask_user:
        # ── SISA 2026-09-16: attribute a planner-DECLARED block to the planner ──
        # A blocked planner emits its reason as customer-language PROSE (Arabic,
        # or "planning_rounds_budget_exhausted: N rounds"). None of those match
        # the `planner_blocked` classifier patterns, so the downstream
        # failure-cause stamp (v2.spec.update_milestone_status) bucketed the
        # milestone `unknown` — invisible on the founder's surface AND skipped by
        # cascade-abort (which ignores unknown-cause streaks → wasted retries).
        # normalize_block_error prefixes the classifiable `planner blocked:`
        # marker ONLY when blocked AND the reason doesn't already carry a more
        # specific planner cause (empty-plan / hallucinated-files / parse-failed),
        # so finer attribution + its corrective retry are preserved. Customer copy
        # is unchanged (rendered from the CAUSE, never this raw scrubbed string).
        from v2.agents.planner_block_cause import (  # noqa: PLC0415
            normalize_block_error,
        )
        return {
            "ok":           False,
            "milestone_id": milestone["id"],
            "todo_id":      todo.get("id", ""),
            "project_id":   milestone.get("project_id", ""),
            "project_name": pname,
            "branch":       prev_branch,  # nothing changed
            "preview_url":  "",
            "files_changed": [],
            "diff_stat":    "",
            "error":        normalize_block_error(
                plan_error, blocked_reason, blocked, _classify_failure_cause,
            ),
        }
    if no_diff:
        # Planner explicitly emitted NO_CHANGES_NEEDED for this project.
        # That's a legitimate "this todo doesn't touch this project"
        # outcome (cross-project todos: e.g. a backend-only fix that
        # the spec routed to both projects optimistically).
        #
        # ── 2026-06-26 zombie fix (founder hit on spec_dbe7 + spec_5176) ──
        # Flip the milestone to terminal (`complete`) RIGHT HERE. The
        # downstream completion-marking in _after_todo_pipeline_result_v2
        # (and the DAG path) only runs when the WHOLE todo_result is ok —
        # so when a SIBLING milestone (another project in the same todo)
        # fails (e.g. PLAN_PARSE_FAILED), the todo is not-ok and this
        # no_diff milestone is never flipped out of 'planning'. The
        # heartbeat sweep then marks it failed after 20 min — the exact
        # "todo gave success without edits, then zombied" symptom. A
        # no_diff milestone is INDEPENDENTLY terminal: flip it now so it
        # can never zombie, and so the spec reaches finalize (where the
        # no-op review gate surfaces it for human review).
        try:
            from v2.spec import update_milestone_status as _ums_nd  # noqa: PLC0415
            _ums_nd(
                milestone["id"], status="complete",
                no_diff=True, no_diff_reason=no_diff_reason, error="",
            )
        except Exception as _nd_err:  # noqa: BLE001
            print(
                f"[pipeline-v2] no_diff milestone-complete flip failed "
                f"mid={milestone.get('id', '?')[:12]}: {_nd_err}",
                flush=True,
            )
        return {
            "ok":           True,
            "milestone_id": milestone["id"],
            "todo_id":      todo.get("id", ""),
            "project_id":   milestone.get("project_id", ""),
            "project_name": pname,
            "branch":       prev_branch,
            "preview_url":  "",
            "files_changed": [],
            "diff_stat":    "",
            "no_diff":      True,
            "no_diff_reason": no_diff_reason, **_sp._vs.persist(milestone["id"], plan_result),  # verified step evidence
        }
    if ask_user:
        # NEVER punt work onto the customer — read-only investigation (2026-09-28) or a file they ALREADY
        # attached (2026-11-01): don't park+ask; a squad-owned cause makes the retry re-drive it (_retry_feedback).
        from v2.agents.clarification_guard import (  # noqa: PLC0415
            asks_user_to_self_serve_diagnostic,
        )
        _redirect = _attctx.redirect_ask(session, milestone, ask_user_question) or (
            f"self_serve_diagnostic: {ask_user_question[:200]}"
            if asks_user_to_self_serve_diagnostic(ask_user_question) else "")
        if _redirect:
            return {
                "ok":            False,
                "milestone_id":  milestone["id"],
                "todo_id":       todo.get("id", ""),
                "project_id":    milestone.get("project_id", ""),
                "project_name":  pname,
                "branch":        prev_branch,
                "preview_url":   "",
                "files_changed": [],
                "diff_stat":     "",
                "awaiting_user_input": False,
                "error":         _redirect,
            }
        # ── Per-conversation clarification budget (loop-breaker) ────────
        # 2026-10-14 (spec_e4a920d5, Example trainer English-name): the per-todo
        # planner path had NO cap. Each customer answer re-drove the todo, the
        # planner re-emitted ask_user, park → answer → re-ask … UNBOUNDED (66
        # planning rounds re-asking the SAME thing in Arabic, which the
        # English-regex self-serve/redundant guards never caught). Reuse #602's
        # per-conversation budget — blind here until now because planner questions
        # were never recorded (record_planner_question fixes that). If the
        # conversation already hit the budget, STOP: fail clean
        # (awaiting_user_input=False) so the resume can't re-park → the loop dies
        # (and the todo is bounded by its own max_attempts). Language-agnostic.
        from clarification.state import (  # noqa: PLC0415
            planner_asks_exhausted,
            record_planner_question,
        )
        _cl_exhausted, _cl_n, _cl_budget = planner_asks_exhausted(
            session.get("phone", "") or "", session.get("tenant_id", "") or "")
        if _cl_exhausted:
            _v2_log().warning(
                "planner_clarification_budget_exhausted",
                mid=str(milestone.get("id", ""))[:14], asked=_cl_n, budget=_cl_budget)
            return {
                "ok":            False,
                "milestone_id":  milestone["id"],
                "todo_id":       todo.get("id", ""),
                "project_id":    milestone.get("project_id", ""),
                "project_name":  pname,
                "branch":        prev_branch,
                "preview_url":   "",
                "files_changed": [],
                "diff_stat":     "",
                "awaiting_user_input": False,
                "error":         (f"clarification_budget_exhausted: asked {_cl_n} "
                                  f"question(s) in window (>= {_cl_budget}); "
                                  f"{ask_user_question[:150]}"),
            }
        record_planner_question(session.get("id", "") or "", ask_user_question)
        # Planner needs clarification → PARK (never auto-retry) and ask the
        # customer. The park / answer / resume loop lives in
        # v2/orchestration/planner_park.py (2026-09-05: pre-fix the question
        # came back ok=False, the retry loops re-planned it as a FAILED attempt
        # 0.2s later, and the customer's answer bounced off the busy state).
        _parked_ok = await _pp.park_and_ask(
            session=session, spec_id=spec.get("id", "") or "", todo=todo,
            todo_idx=todo_idx, total=total, milestone=milestone,
            project_name=pname, question=ask_user_question,
            wa_send=wa_send, safe_send=_safe_send,
        )
        # 2026-09-11 (spec_ad2f27bd): SISA SAFETY NET — see
        # `_record_redundant_clarification`. A clarification is a LEGITIMATE
        # state, so it never writes a failure_cause; when the planner asks for a
        # URL/path the request ALREADY gave, stamp it squad-owned so SISA sees it.
        _redundant = _record_redundant_clarification(
            spec=spec, session=session, milestone=milestone,
            question=ask_user_question,
        )
        _err_prefix = (
            "redundant_clarification" if _redundant
            else "planner_needs_clarification"
        )
        return {
            "ok":           False,
            "milestone_id": milestone["id"],
            "todo_id":      todo.get("id", ""),
            "project_id":   milestone.get("project_id", ""),
            "project_name": pname,
            "branch":       prev_branch,
            "preview_url":  "",
            "files_changed": [],
            "diff_stat":    "",
            "awaiting_user_input": _parked_ok,
            "error":        f"{_err_prefix}: {ask_user_question[:200]}",
        }

    # ── 2a-bis) Sensitive-scope approval gate ───────────────────────
    # Founder rule 2026-05-15 (replaces feedback_infra_files_forbidden):
    # the agent CAN plan changes to migrations / IaC / CI / secrets /
    # prod config / governance, but it cannot EXECUTE them without
    # explicit owner / super_admin ack. Scan the machine_plan; if any
    # path trips the deny-list, park the milestone in awaiting_approval
    # and let the approval-reply path resume it later.
    #
    # Resume-after-approve: if the session already has an
    # approval_request for THIS milestone with status='approved', the
    # gate has already been satisfied — skip the scan entirely.
    _already_approved = False
    try:
        _ar = None
        # Re-load fresh from DB so we see what the reply handler wrote.
        import db as _db
        with _db.get_cursor() as _cur:
            _cur.execute(
                "SELECT approval_request FROM v2_sessions WHERE id = %s",
                (session.get("id", ""),),
            )
            _row = _cur.fetchone()
        if _row and _row.get("approval_request"):
            _ar = _row["approval_request"]
            import json as _json
            if isinstance(_ar, str):
                _ar = _json.loads(_ar)
            if (isinstance(_ar, dict)
                and _ar.get("status") == "approved"
                and _ar.get("milestone_id") == milestone.get("id")):
                _already_approved = True
                print(
                    f"[pipeline-v2] approval_gate SKIP — mid="
                    f"{milestone.get('id', '?')[:12]} already approved "
                    f"by {_ar.get('decided_by_user_id', '?')}",
                    flush=True,
                )
    except Exception as _check_err:
        # Cache-check failure is non-fatal; fall through to scan-as-usual.
        print(f"[pipeline-v2] approval-check failed (proceeding): {_check_err}", flush=True)

    try:
        from v2.approval_gate import build_request, open_gate
        if _already_approved:
            _approval_req = None
        else:
            _plan_obj = _sp._parse_plan_json(plan_text) or {}
            _machine_plan = _plan_obj.get("machine_plan") or {}
            _approval_req = build_request(
                session=session, spec=spec, todo=todo,
                milestone=milestone, project=project,
                machine_plan=_machine_plan,
            )
    except Exception as _ag_err:
        print(
            f"[pipeline-v2] approval_gate build_request failed mid="
            f"{milestone.get('id', '?')[:12]}: {_ag_err!r}",
            flush=True,
        )
        _approval_req = None

    if _approval_req is not None:
        # The plan touched sensitive scope. Persist + notify approvers
        # + tell the customer we're paused. We're already inside an
        # async function, so the gate's async sends compose cleanly.
        try:
            _channel = session.get("channel", "web") or "web"
            _chat_id = session.get("chat_id", phone) or phone

            async def _send_customer(msg: str) -> None:
                await _safe_send(
                    wa_send, phone, msg, _channel, _chat_id,
                )

            from v2.approval_channels import send_to_approver
            # ── 2026-05-18 (Phase E: E3 + E4) ──
            # `open_gate` now returns bool — False when zero approvers
            # were reachable OR when the request had no approvers
            # configured. Pre-fix: any of those silently parked the
            # milestone in `awaiting_approval` forever with no
            # reachable channel; customer waited indefinitely. We
            # treat False as a real failure and return ok=False with
            # a `approval_gate_open_failed` error so the cascade-
            # abort + retry machinery can surface it.
            _gate_ok = await open_gate(
                request=_approval_req,
                session=session,
                send_to_approver=send_to_approver,
                send_to_customer=_send_customer,
            )
            if not _gate_ok:
                _open_err_msg = (
                    "approval_gate_open_failed: zero approvers reachable or none configured "
                    f"for ref={_approval_req.ref_code}"
                )
                print(
                    f"[pipeline-v2] {_open_err_msg} mid={milestone['id'][:12]}",
                    flush=True,
                )
                return {
                    "ok":           False,
                    "milestone_id": milestone["id"],
                    "todo_id":      todo.get("id", ""),
                    "project_id":   milestone.get("project_id", ""),
                    "project_name": pname,
                    "branch":       prev_branch,
                    "preview_url":  "",
                    "files_changed": [],
                    "diff_stat":    "",
                    "error":        _open_err_msg,
                }
            print(
                f"[pipeline-v2] approval_gate OPENED for mid={milestone['id'][:12]} "
                f"ref={_approval_req.ref_code} cats="
                f"{sorted({h['category'] for h in _approval_req.scope_hits})}",
                flush=True,
            )
        except Exception as _open_err:
            # Phase E: E4 — any exception from open_gate is now a hard
            # failure (was: print + park in awaiting_approval).
            _open_err_msg = (
                f"approval_gate_open_failed: {type(_open_err).__name__}: "
                f"{str(_open_err)[:200]}"
            )
            print(
                f"[pipeline-v2] {_open_err_msg} mid={milestone.get('id', '?')[:12]}",
                flush=True,
            )
            return {
                "ok":           False,
                "milestone_id": milestone["id"],
                "todo_id":      todo.get("id", ""),
                "project_id":   milestone.get("project_id", ""),
                "project_name": pname,
                "branch":       prev_branch,
                "preview_url":  "",
                "files_changed": [],
                "diff_stat":    "",
                "error":        _open_err_msg,
            }

        # Park: return ok=False with awaiting_approval marker. Outer
        # todo-pipeline must NOT advance to the next todo until the
        # approval reply comes in (handled by _after_todo_pipeline_result_v2).
        return {
            "ok":           False,
            "milestone_id": milestone["id"],
            "todo_id":      todo.get("id", ""),
            "project_id":   milestone.get("project_id", ""),
            "project_name": pname,
            "branch":       prev_branch,
            "preview_url":  "",
            "files_changed": [],
            "diff_stat":    "",
            "awaiting_approval":  True,
            "approval_request_id": _approval_req.request_id,
            "approval_ref_code":   _approval_req.ref_code,
            "error":               "",
        }

    # ── 2b) Execute via the existing serial-chain executor ──────────
    # `_run_one_serial_todo` handles branch chaining via `prev_branch`
    # (push branch + commit on top, no PR). `is_last` controls whether
    # the executor calls `gh pr create` after pushing — we pass True
    # only when this is the LAST todo to touch this project, so the
    # PR opens once per project with all of the project's commits
    # chained on its branch. For mid-chain todos `is_last=False`, the
    # branch is pushed and the next todo for this project builds on it.
    # Stage reaction (🔧): plan landed, executor starting. Same per-
    # project fan-out + idempotent dedupe as the 🗺️ reaction above.
    await _react_to_todo(
        spec_id=spec.get("id", "") or "",
        todo_idx=todo_idx,
        stage="running",
        phone=phone,
        channel=session.get("channel", "web") or "web",
        chat_id=session.get("chat_id", phone) or phone,
    )
    refreshed_ms = _sp.get_milestone(milestone["id"]) or milestone
    try:
        exec_result = await _sp._run_one_serial_todo(
            session=session,
            project_id=milestone.get("project_id", ""),
            mid=milestone["id"],
            ms=refreshed_ms,
            idx=todo_idx,
            total=total,
            prev_branch=prev_branch,
            is_last=is_last_for_project,
            feedback=feedback,   # the redo directive MUST reach the executor (2026-09-06)
            wa_send=wa_send,
        )
    except BaseException as _x_err:
        print(
            f"[pipeline-v2] _run_one_serial_todo crashed mid={milestone['id'][:12]} "
            f"project={pname}: {_x_err!r}",
            flush=True,
        )
        return _ms_failure_dict(
            milestone, {project.get("id", ""): project} if project else {},
            error=f"execute_crashed: {type(_x_err).__name__}: {str(_x_err)[:200]}",
        )

    # ── 2026-08-03 zombie root-fix: persist no_diff terminal EARLY ──
    # A NO_CHANGES (no_diff) executor result must mark its milestone
    # `complete` the INSTANT the executor concludes it — NOT later in the
    # post-todo no_diff block (spec_pipeline_v2 ~4185), which a hung-claim
    # recovery re-drive / sibling-fail / mid-todo crash can skip, stranding
    # the row at 'executing' forever. Real incident: spec_4d436c35 — the
    # Studyportal frontend concluded NO_CHANGES (GATE-3, no_diff=True) but
    # the re-driven parallel todo path never reached the downstream writer,
    # so finalize was REFUSED on a non-terminal milestone for 20+ min (a
    # silent zombie, invisible to the finalize-zombie sweep). Writing here —
    # the earliest point where both milestone_id and exec_result.no_diff are
    # known — makes the terminal state independent of anything downstream.
    # Idempotent with the post-todo no_diff block (belt-and-suspenders).
    if exec_result.get("no_diff"):
        try:
            from v2.spec import update_milestone_status as _ums_early_nd  # noqa: PLC0415
            _ums_early_nd(
                milestone["id"], status="complete", no_diff=True,
                no_diff_reason=exec_result.get("no_diff_reason", "") or "",
                # GATE-3 disk-verified stamp (v2/no_change_evidence) — carried,
                # never fabricated here (tripwire-walled).
                no_change_verified=bool(exec_result.get("no_change_verified")),
                error="",
            )
        except Exception as _early_nd_err:  # noqa: BLE001
            from observability.logging import get_logger as _gl_end  # noqa: PLC0415
            _gl_end("pipeline_v2").warning(
                "early_no_diff_terminal_write_failed",
                milestone=str(milestone.get("id", ""))[:14],
                error=str(_early_nd_err)[:160])

    # Normalize the executor's result into the v2 milestone shape.
    # A4: propagate no_diff so downstream message rendering + retry
    # logic + milestone-status writer can distinguish "legitimately
    # no work needed" from a real success-with-edits OR a failure.
    return {
        "ok":             bool(exec_result.get("ok")),
        "milestone_id":   milestone["id"],
        "todo_id":        todo.get("id", ""),
        # BLOCKER 1A (2026-06-12): the finalize contract-verify loop skips
        # any milestone lacking `todo_idx` — so without this EVERY milestone
        # was dropped from the aggregation and the verifier always got empty
        # diffs. 0-based authoring index, matches the contract party idx.
        "todo_idx":       todo_idx,
        "project_id":     milestone.get("project_id", ""),
        "project_name":   exec_result.get("project_name", pname),
        "branch":         exec_result.get("branch") or prev_branch,
        "preview_url":    exec_result.get("preview_url") or exec_result.get("pr_url") or "",
        "pr_url":         exec_result.get("pr_url") or "",
        "files_changed":  exec_result.get("files_changed") or [],
        "diff_stat":      exec_result.get("diff_stat") or "",
        # Per-file diff for the finalize contract verifier (GAP 1).
        "diff_per_file":  exec_result.get("diff_per_file") or {},
        "error":          exec_result.get("error") or "",
        "no_diff":        bool(exec_result.get("no_diff")),
        "no_diff_reason": exec_result.get("no_diff_reason") or "",
        # GATE-3 disk-verified no-op stamp + its evidence — the empty-
        # completion guard reclassifies (not erases) a verified cross-project
        # no-op instead of accusing a correct spec (spec_4092b8c). Carried,
        # never fabricated here (tripwire-walled).
        "no_change_verified": bool(exec_result.get("no_change_verified")),
        "no_change_evidence": exec_result.get("no_change_evidence") or {},
        # Carry the executor's final text so the CONTRACT_INVALID escape-hatch
        # marker reaches _enforce_contracts_after_todo (v2 normalization used to
        # drop it, stranding the marker).
        "response_text":  exec_result.get("response_text") or "",
    }


# ═════════════════════════════════════════════════════════════════════
# Post-todo handling — park for preview approval or advance
# ═════════════════════════════════════════════════════════════════════


def _enforce_contracts_after_todo(session, spec, todo, todo_result, idx) -> None:
    """Contract enforcement after a todo commits — Layer A then Layer B.

    A (route_lock, BINDING, flag contract_route_lock): the todo must emit the
    contract's route EXACTLY. A divergent route flips the todo to an internal
    re-do (bounded) with an exact-literal directive — so all parties converge
    on ONE route (spec_43d3d7d6: 3 different endpoints ship no more). When A
    re-does, B is skipped this pass.

    B (feedforward, flag contract_feedforward): once the producer's route is
    settled, re-pin any contract it produces to that real route so downstream
    cross-repo consumers plan against reality. Never raises."""
    try:
        projects = _sp._load_projects_json("projects") or {}
    except Exception as _proj_err:  # noqa: BLE001
        _v2_log().warning("contract_enforce_projects_load_failed", error=str(_proj_err))
        projects = {}
    # Attempt every gate budgets on (persisted counter ∨ DAG-stamped attempt).
    _att = _cr.enforcement_attempt_no(session, todo_result, idx, _v2_data_from_session)
    # CONTRACT_INVALID escape hatch (FIRST): if the agent declared a contract
    # genuinely impossible (instead of silently substituting), escalate to the
    # contract engine — relock it EXPLICITLY (version bump, reason), clear the
    # stale lock, RE-PLAN the affected parties that already committed, and re-do
    # THIS todo against the new version. Party-scoped + idempotent; detection is
    # strict so the instruction text can't self-trigger. Appends to the real
    # error, never replaces it.
    try:
        from v2.contracts import contract_invalid as _ci  # noqa: PLC0415
        from v2.contracts import route_lock as _ci_rl  # noqa: PLC0415
        _ci_found = _ci.detect(todo_result)
        if _ci_found:
            _cpid, _ctidx, _ctid = _ci_rl._todo_identity(todo, todo_result,
                                                         todo_idx=idx)
            _ci_res = _ci.handle(session=session, spec=spec, invalids=_ci_found,
                                 pid=_cpid, tidx=_ctidx, tid=_ctid,
                                 attempt_no=_att)
            if _ci_res.get("relocked"):
                _prev_err = str(todo_result.get("error") or "").strip()
                _dir = _ci.redo_directive(_ci_res["relocked"])
                todo_result["ok"] = False
                todo_result["error"] = (_prev_err + "\n\n" + _dir).strip()
                _v2_log().warning("contract_invalid_escalated", todo=idx + 1,
                                  relocked=_ci_res["relocked"],
                                  replanned=_ci_res.get("affected"))
                return
    except Exception as _ci_err:  # noqa: BLE001
        _v2_log().warning("contract_invalid_skipped", error=str(_ci_err))
    try:
        from v2.contracts import route_lock as _rl  # noqa: PLC0415
        _directive = _rl.enforce(session=session, todo=todo, todo_result=todo_result,
                                 attempt_no=_att, projects=projects,
                                 spec=spec, todo_idx=idx)
        if _directive:
            todo_result["ok"] = False
            todo_result["error"] = _directive
            _v2_log().warning("contract_route_lock_redo", todo=idx + 1, attempt=_att)
            return
    except Exception as _rl_err:  # noqa: BLE001
        _v2_log().warning("contract_route_lock_skipped", error=str(_rl_err))
    # A2 (producer_completeness): route_lock enforces route DRIFT but SKIPS a
    # producer that built NOTHING for a required contract endpoint (its own
    # comment: "None when the party emitted nothing"). FORCE the build — a
    # producer todo that did not implement its contract endpoint is flipped to an
    # internal re-do with a hard "build METHOD /path" directive (spec_d70647e5:
    # backend built 0/6 endpoints yet shipped `completed`). The contract-
    # injection prompt TELLS the model; this is what FORCES it. Enforced directly
    # (bounded by the re-do budget). Never raises.
    try:
        from v2.contracts import producer_completeness as _pcomp  # noqa: PLC0415
        _pc_directive = _pcomp.enforce(
            session=session, todo=todo, todo_result=todo_result, projects=projects,
            spec=spec, todo_idx=idx, attempt_no=_att,
            tenant_id=(session.get("tenant_id") or "")
            if isinstance(session, dict) else "")
        if _pc_directive:
            todo_result["ok"] = False
            todo_result["error"] = _pc_directive
            _v2_log().warning("producer_completeness_redo", todo=idx + 1)
            return
    except Exception as _pc_err:  # noqa: BLE001
        _v2_log().warning("producer_completeness_skipped", error=str(_pc_err))
    # C (selector_coherence, flag selector_coherence): NOT a contract — applies
    # even single-repo. A default/mode selector flipped to a value the paired
    # view never renders (spec_59a5cc37: mode 'password'→'otp', template reads
    # `mode` 0 times) is an internal re-do: wire the branch into the view, or
    # don't change the default. Bounded, deterministic, shadow-first. Never raises.
    try:
        from v2 import selector_coherence as _sc  # noqa: PLC0415
        _sc_att = _att
        _sc_directive = _sc.enforce(session=session, todo=todo,
                                    todo_result=todo_result, attempt_no=_sc_att)
        if _sc_directive:
            todo_result["ok"] = False
            todo_result["error"] = _sc_directive
            _v2_log().warning("selector_coherence_redo", todo=idx + 1, attempt=_sc_att)
            return
    except Exception as _sc_err:  # noqa: BLE001
        _v2_log().warning("selector_coherence_skipped", error=str(_sc_err))
    # D (route_coherence, flag route_coherence): the todo RENAMED/REMOVED an
    # existing backend route that a SIBLING project still calls (spec_1577c23a:
    # renamed bundle-offer-purchases → BundleOfferPurchases while adding report
    # columns; the frontend still calls the old path → 404). route_lock is silent
    # (no plan-derived contract for a pre-existing route) and redgreen is blind
    # (backend build green, break is cross-repo). Restore the route → internal
    # re-do. Bounded, deterministic, shadow-first. Never raises.
    try:
        from v2 import route_coherence as _rc  # noqa: PLC0415
        _rc_att = _att
        _rc_directive = _rc.enforce(session=session, spec=spec, todo=todo,
                                    todo_result=todo_result, projects=projects,
                                    attempt_no=_rc_att)
        if _rc_directive:
            todo_result["ok"] = False
            todo_result["error"] = _rc_directive
            _v2_log().warning("route_coherence_redo", todo=idx + 1, attempt=_rc_att)
            return
    except Exception as _rc_err:  # noqa: BLE001
        _v2_log().warning("route_coherence_skipped", error=str(_rc_err))
    # E (route_existence enforce, flag route_existence_enforce, default OFF): the
    # MIRROR of route_coherence — THIS todo is a CONSUMER that calls a backend
    # route NO producer serves at that path (the resource exists at a DIFFERENT
    # path → 404; verified live: spec_0679d9ffd POST /api/courses/grantcertificatelist,
    # spec_b1ea9dae5 B2B sub-library, both partial_success). route_coherence catches
    # the producer REMOVING a route; this catches the consumer CALLING an unserved
    # one. Realign the consumer to the backend's REAL route → bounded internal re-do
    # so the projects actually agree (not just a finalize RED-hold). ABSENT
    # (resource nowhere → genuinely new/external) stays silent. Never raises.
    try:
        from v2 import route_existence_enforce as _ree  # noqa: PLC0415
        _ree_directive = _ree.redo_directive_for_todo(
            session=session, spec=spec, todo=todo, todo_result=todo_result,
            projects=projects, attempt_no=_att)
        if _ree_directive:
            todo_result["ok"] = False
            todo_result["error"] = _ree_directive
            _v2_log().warning("route_existence_redo", todo=idx + 1, attempt=_att)
            return
    except Exception as _ree_err:  # noqa: BLE001
        _v2_log().warning("route_existence_redo_skipped", error=str(_ree_err))
    # Hybrid lock (2026-08-15): if THIS todo is a contract CONSUMER that just
    # committed, stamp the contracts it consumed as locked BEFORE the producer
    # reconcile below — so a later producer-drift can't silently re-pin a
    # contract a consumer already depends on. Enforced directly by the reconcile
    # guard (a locked contract can't be re-pinned). Never raises.
    try:
        from v2.contracts import lock_semantics as _lock  # noqa: PLC0415
        _lock.mark_consumer_locks(
            session=session, spec=spec, todo=todo, todo_result=todo_result,
            projects=projects, todo_idx=idx)
    except Exception as _lk_err:  # noqa: BLE001
        _v2_log().warning("contract_lock_mark_skipped", error=str(_lk_err))
    try:
        from v2.contracts import feedforward as _ff  # noqa: PLC0415
        _ff.reconcile_after_producer(
            session=session, spec=spec, todo=todo, todo_result=todo_result,
            projects=projects, todo_idx=idx)
    except Exception as _ff_err:  # noqa: BLE001
        _v2_log().warning("contract_feedforward_skipped", error=str(_ff_err))


def _enforce_revise_contradiction_after_todo(session, spec, todo_result, idx) -> None:
    """Consume the customer's revise-contradiction after a todo commits.

    When the customer REVISED this spec asserting the behaviour is broken (a real
    bug / still missing) and the executor STILL returned an all-no-change result,
    a repeat no-change is a KNOWN-WRONG answer. Flip the todo to a bounded ONE-SHOT
    re-do (fix it, or declare BLOCKED) instead of silently completing as
    `no_changes_needed` — mirroring the route-lock / verbatim-spec re-do shape
    above (block == internal re-do, never a customer reject).

    Fires AT MOST ONCE per spec (a `revise_contradiction_redone` flag in the v2
    blob): if the executor is told and STILL returns no-change on the re-do, that
    no-change is then honestly accepted — so a genuinely-legitimate no-change is
    never converted into a hard failure. Precondition is `analysis.revision_feedback`
    non-empty, so this can ONLY ever fire on a customer revise re-run. The
    empty_completion classifier and the grounded no-change verifier are untouched
    (orthogonal signal: customer feedback, not on-disk evidence). Never raises."""
    try:
        if not todo_result.get("ok"):
            return  # a prior guard already flipped this todo — don't double-handle
        revision_feedback = str(
            (spec.get("analysis") or {}).get("revision_feedback") or "").strip()
        if not revision_feedback:
            return  # not a revise re-run — nothing to contradict
        v2 = _v2_data_from_session(session) or {}
        if v2.get("revise_contradiction_redone"):
            return  # already forced one re-do for this spec — accept the no-change now
        prior_milestones: list = []
        for _ct in (v2.get("completed_todos") or []):
            prior_milestones.extend((_ct or {}).get("milestones") or [])
        from v2.agents.revise_contradiction_guard import (  # noqa: PLC0415
            detect_contradicted_no_change,
        )
        _fire, _reason = detect_contradicted_no_change(
            revision_feedback,
            todo_result.get("milestones") or [],
            prior_milestones,
        )
        if not _fire:
            return
        _prev = str(todo_result.get("error") or "").strip()
        _directive = "contradicted_no_change: " + _reason
        todo_result["ok"] = False
        todo_result["error"] = (_prev + "\n\n" + _directive).strip() if _prev else _directive
        v2["revise_contradiction_redone"] = True
        _v2_persist(session.get("id", "") or "", v2, session=session)
        _v2_log().warning(
            "revise_contradiction_redo", todo=idx + 1,
            **text_meta(revision_feedback, "feedback"))
    except Exception as _rc_err:  # noqa: BLE001 — advisory; never block the pipeline
        _v2_log().warning("revise_contradiction_skipped", error=str(_rc_err))


async def _after_todo_pipeline_result_v2(
    *,
    session: dict,
    spec: dict,
    todo: dict,
    todo_result: dict,
    idx: int,
    total: int,
    wa_send: Callable,
) -> None:
    """Render per-todo summary, park session for preview approval.

    The customer's reply will land in `on_preview_reply_v2` which
    advances to the next todo on ✅, re-runs current todo on 📝,
    or finalizes the spec on ❌.
    """
    sid = session["id"]
    phone = session["phone"]
    channel = session.get("channel", "web") or "web"
    chat_id = session.get("chat_id", phone) or phone

    # ── Approval-gate park (2026-05-15) ─────────────────────────────
    # If ANY milestone in this todo returned `awaiting_approval=True`,
    # the sensitive-scope gate fired inside _run_one_todo_one_project_v2.
    # It already (a) persisted session.approval_request, (b) flipped
    # session.state to 'awaiting_approval', (c) sent the customer a
    # "⏸️ paused" message, and (d) DM'd the owner/super_admins.
    #
    # Don't render "hit a snag", don't auto-retry, don't advance —
    # the approval-reply handler is the only thing that should re-fire
    # this todo (via spec_pipeline_resumer.resume_after_approval_decision).
    _parked_for_approval = _pp.parked_kind(todo_result)
    if _parked_for_approval:
        print(
            f"[pipeline-v2] todo {idx + 1}/{total} parked for {_parked_for_approval} "
            f"(sid={sid[:12]}) — no retry, no advance",
            flush=True,
        )
        return

    # Contract enforcement (Layer A route-lock BINDING + Layer B feed-forward).
    _enforce_contracts_after_todo(session, spec, todo, todo_result, idx)

    # Consume the customer's revise-contradiction (serial/preview path): a
    # no-change the customer already rejected is flipped to a bounded one-shot
    # re-do so the silent auto-retry re-executes instead of completing as
    # no_changes_needed. Skips if a prior guard already flipped this todo.
    _enforce_revise_contradiction_after_todo(session, spec, todo_result, idx)

    # ── Verbatim-spec enforcement (2026-07-12) ── customer pasted literal C#
    # decls; Squad RENAMED 12/14. If this todo's diff WRITES prop declarations
    # while contracted names are absent from added lines, delivery is WRONG —
    # flip to failure so the silent auto-retry re-executes with a corrective
    # directive (block = internal re-do, never a customer reject).
    try:
        if todo_result.get("ok"):
            _vb_ids = (session.get("data") or {}).get(
                "discovery_verbatim_identifiers")
            if isinstance(_vb_ids, list) and _vb_ids:
                from v2.verbatim_spec import (  # noqa: PLC0415
                    diff_implements_contract,
                    missing_from_diff,
                )
                _vb_diffs: list[str] = []
                for _ms_vb in (todo_result.get("milestones") or []):
                    _dpf = _ms_vb.get("diff_per_file") or {}
                    if isinstance(_dpf, dict):
                        _vb_diffs.extend(str(v) for v in _dpf.values())
                if _vb_diffs and diff_implements_contract(_vb_diffs):
                    _vb_missing = missing_from_diff(_vb_ids, _vb_diffs)
                    if _vb_missing:
                        todo_result["ok"] = False
                        todo_result["error"] = (
                            "VERBATIM_SPEC_VIOLATION: the delivered code "
                            "renamed/omitted identifiers the customer pasted "
                            "literally: " + ", ".join(_vb_missing[:14])
                        )
                        print(
                            f"[pipeline-v2] verbatim-spec violation on todo "
                            f"{idx + 1}/{total} — {len(_vb_missing)} "
                            f"identifier(s) missing → internal re-do "
                            f"(sid={sid[:12]})",
                            flush=True,
                        )
    except Exception as _vb_chk_err:  # noqa: BLE001
        print(
            f"[pipeline-v2] verbatim-spec check crashed (non-fatal): "
            f"{type(_vb_chk_err).__name__}",
            flush=True,
        )

    # Flush per-milestone status BEFORE we park, else the row stays
    # 'executing' and the 30-min resumer sweep fails it (2026-05-07 S-2NWVTG.M1).
    # ── 2026-06-26 zombie fix: no_diff is independently terminal ──
    # Mark NO-CHANGE (no_diff) milestones `complete` REGARDLESS of whether
    # the aggregate todo_result is ok. When a SIBLING milestone in the
    # same todo fails, todo_result.ok is False → the success block below
    # is skipped → an ok no_diff milestone strands in 'planning'/'executing'
    # until the heartbeat sweep kills it (the founder's "success without
    # edits then zombie" symptom on spec_dbe7/spec_5176). Idempotent +
    # complements the planner-path source fix above; also covers the
    # EXECUTOR no_diff path (claude_runner GATE-3 NO_CHANGES_NEEDED).
    try:
        from v2.spec import update_milestone_status as _ums_nd2  # noqa: PLC0415
        for ms in todo_result.get("milestones") or []:
            _mid_nd = ms.get("milestone_id") or ""
            if not (ms.get("no_diff") and _mid_nd):
                continue
            try:
                _ums_nd2(_mid_nd, status="complete", no_diff=True,
                         no_diff_reason=ms.get("no_diff_reason", "") or "",
                         no_change_verified=bool(ms.get("no_change_verified")),
                         error="")
            except Exception:
                pass
    except Exception:
        pass
    # SISA 2026-08-15 (planner): a milestone the executor verified ok (ms.ok) that shipped a REAL commit/PR but whose SIBLING todo failed is skipped by BOTH ok-gated completion blocks (success + per-todo push) → strands 'executing' → zombie-reaped `failed`, erasing the shipped PR (prod spec_fb293485784141dc; also breaks todo_state_reconcile's "milestones terminal at finalize"). Fires only when the aggregate todo failed; the ms.ok+artifact guard never fabricates completion. Self-guarded in the module.
    if _cr.shipped_reconcile_allowed(todo_result):   # never on a gate REJECTION (CONTRACT_/contradicted/verbatim) — a rejected commit is not shipped
        from v2.agents.shipped_milestone_reconcile import reconcile_shipped_milestones as _rsm  # noqa: PLC0415
        _rsm(todo_result.get("milestones") or [])

    # Successful milestones flip to status='complete' with the PR URL
    # (or empty if the gate hasn't opened the PR yet) and the branch
    # so post-task auditability is correct. Failed milestones stay
    # at whatever status the executor's failure path set.
    if todo_result.get("ok"):
        try:
            from v2.spec import update_milestone_status as _ums  # noqa: PLC0415
            for ms in todo_result.get("milestones") or []:
                if not ms.get("ok"):
                    continue
                mid = ms.get("milestone_id") or ""
                if not mid:
                    continue
                try:
                    _ums(
                        mid,
                        status="complete",
                        pr_url=ms.get("pr_url", "") or "",
                        pr_branch=ms.get("branch", "") or "",
                        commit_sha=ms.get("commit_sha", "") or "",
                        error="",
                        # A4: tag no_diff milestones so customer message
                        # renderer + admin views can distinguish "no
                        # edits needed in this project" from a real
                        # success-with-edits.
                        no_diff=bool(ms.get("no_diff")),
                        no_diff_reason=ms.get("no_diff_reason", "") or "",
                        no_change_verified=bool(ms.get("no_change_verified")),
                    )
                except Exception as _mu_err:
                    print(
                        f"[pipeline-v2] update_milestone_status failed "
                        f"for ms={mid[:12]} after todo {idx+1}/{total}: "
                        f"{_mu_err}",
                        flush=True,
                    )
        except Exception as _ums_err:
            print(
                f"[pipeline-v2] could not import update_milestone_status: "
                f"{_ums_err}",
                flush=True,
            )

    # 2026-05-10 founder pivot: no per-todo customer gate. Within
    # one spec, todos auto-flow. The single customer-visible gate is
    # spec approval (already passed by the time we get here).
    #
    # On success: send the success message, chain to the next todo.
    # On failure: NO customer-visible "todo failed" — auto-retry up to
    # MAX_ATTEMPTS, then advance silently. Successful todos already
    # shipped real PRs; never throw them away because a later todo
    # had trouble.
    if todo_result.get("ok"):
        # ── 2026-05-18 (Phase C: C1) ──
        # Pre-fix: `auto_retry_count[idx]` accumulated forever — even
        # successful retries left their attempt-count entries in the
        # dict, and `_budget_used = sum(max(0, v-1) for v in ...)`
        # then counted past successes against future todos' budget.
        # Customer's spec hit "budget exhausted" on todo 7's FIRST
        # failure because todos 0-2 each had recorded {0: 3, 1: 2,
        # 2: 2} from earlier successful retries. Drop the entry on
        # success so the budget reflects ONLY in-flight failures.
        try:
            _v2_success = _v2_data_from_session(session) or {}
            _retries_success = dict(_v2_success.get("auto_retry_count") or {})
            if str(idx) in _retries_success:
                _retries_success.pop(str(idx), None)
                _v2_success["auto_retry_count"] = _retries_success
                from v2.agents.exhaustion_error import clear_todo  # noqa: PLC0415,I001
                _v2_success["last_real_error_per_todo"] = clear_todo(_v2_success.get("last_real_error_per_todo"), idx)  # SISA F1: drop the real-error stash on success too, else a re-run of this idx that exhausts empty would resurrect this fixed error
                _v2_persist(sid, _v2_success, session=session)
        except Exception as _br_err:
            print(
                f"[pipeline-v2] auto_retry_count clear on success "
                f"failed (non-fatal): {_br_err}",
                flush=True,
            )
        msg = _format_todo_preview_message(todo, todo_result, idx, total)
        # 2026-05-20: the live `💸 $X spent` line was REMOVED from the
        # customer-facing per-todo message. Spec spend is ops-only —
        # the customer must never see the LLM/build cost. Cost data
        # still lands in the `costs` table + admin panel via
        # cost.meter.charge(); it just isn't rendered into channel
        # messages.
        # When reactions are on, suppress success-path preview — the ✅
        # reaction + final spec summary cover it. Failures still send.
        if not (_todo_reactions_enabled() and todo_result.get("ok")):
            await _safe_send(wa_send, phone, msg, channel, chat_id)
        try:
            v2_for_sha = _v2_data_from_session(session)
            spec_id_for_pool = _resolve_spec_id_for_pool(session)
            if not spec_id_for_pool:
                raise RuntimeError("spec_id unresolved — refusing to record SHA at session_id path")
            last_good = _pairs_to_dict(v2_for_sha.get("last_good_sha_per_project") or [])
            for ms in todo_result.get("milestones") or []:
                pid = ms.get("project_id") or ""
                if not pid:
                    continue
                ws_path = _ws_pool.workspace_path(spec_id_for_pool, pid)
                sha = _ws_pool.head_sha(ws_path)
                if sha:
                    last_good[pid] = sha
            v2_for_sha["last_good_sha_per_project"] = _dict_to_pairs(last_good)
            _v2_persist(sid, v2_for_sha, session=session)
        except Exception as _sh_err:
            print(
                f"[pipeline-v2] L-heavy last_good_sha record failed "
                f"(non-fatal — retry recovers from the remote branch): "
                f"{_sh_err}",
                flush=True,
            )
        try:
            _spec_id_push = _resolve_spec_id_for_pool(session)
            _projects_push = _sp._load_projects_json("projects") or {}
            _pushed: set[str] = set()
            for ms in todo_result.get("milestones") or []:
                _pid = ms.get("project_id") or ""
                _branch = (ms.get("branch") or "").strip()
                _ms_id = (ms.get("milestone_id") or "").strip()
                if not (_spec_id_push and _pid and _branch):
                    continue
                if _pid in _pushed:
                    continue
                _pushed.add(_pid)
                try:
                    _ok_push, _err_push = await _lheavy_push_branch(
                        spec_id=_spec_id_push,
                        project_id=_pid,
                        project=_projects_push.get(_pid) or {},
                        branch=_branch,
                    )
                    if _ok_push:
                        print(
                            f"[pipeline-v2] per-todo push ok — work is "
                            f"durable on the remote branch "
                            f"project={_pid[:14]} branch={_branch}",
                            flush=True,
                        )
                        # ── 2026-05-23 (Example/Acme zombie fix) ──
                        # The push is the DURABLE proof the work is done.
                        # Three layers of durability — they fail
                        # independently so we record in all three:
                        #
                        #   1. milestones DB row status='complete' +
                        #      branch + commit_sha (primary; what
                        #      finalize reads)
                        #   2. S3 push manifest (secondary; survives
                        #      DB write failures AND container restarts
                        #      AND workspace wipes — the reconciler
                        #      reads this when (1) is stale/missing)
                        #   3. The remote branch on GitHub itself
                        #      (tertiary, manual recovery only)
                        #
                        # Pre-fix only (3) existed AND the milestone
                        # status flip at line 2754 was gated on
                        # `todo_result.ok && ms.ok`. When the gate
                        # rejected the flip, (1) stayed at 'executing'
                        # and the spec stranded.
                        try:
                            _push_ws_path = _ws_pool.workspace_path(
                                _spec_id_push, _pid,
                            )
                            _push_head_sha = _ws_pool.head_sha(_push_ws_path) or ""
                        except Exception:
                            _push_head_sha = ""

                        # Layer 1: DB row
                        try:
                            from v2.spec import (
                                update_milestone_status as _ums_push,  # noqa: PLC0415
                            )
                            if _ms_id:
                                _ums_push(
                                    _ms_id,
                                    status="complete",
                                    pr_branch=_branch,
                                    commit_sha=_push_head_sha,
                                    error="",
                                )
                        except Exception as _mu_push_err:
                            print(
                                f"[pipeline-v2] post-push milestone "
                                f"status flip failed for ms={_ms_id[:12]} "
                                f"(non-fatal — S3 manifest + "
                                f"recovery_agent will reconcile): "
                                f"{_mu_push_err}",
                                flush=True,
                            )

                        # Layer 2: S3 manifest
                        try:
                            from v2.orchestration.push_manifest import (
                                write_push_manifest as _wpm,  # noqa: PLC0415
                            )
                            if _ms_id:
                                _wpm(
                                    spec_id=_spec_id_push,
                                    project_id=_pid,
                                    milestone_id=_ms_id,
                                    branch=_branch,
                                    commit_sha=_push_head_sha,
                                )
                        except Exception as _mfst_err:
                            print(
                                f"[pipeline-v2] post-push S3 manifest "
                                f"write failed for ms={_ms_id[:12]} "
                                f"(non-fatal — DB row is primary): "
                                f"{_mfst_err}",
                                flush=True,
                            )
                    else:
                        print(
                            f"[pipeline-v2] per-todo push failed "
                            f"(non-fatal — finalize retries) "
                            f"project={_pid[:14]} branch={_branch}: "
                            f"{_err_push}",
                            flush=True,
                        )
                except Exception as _pe:
                    print(
                        f"[pipeline-v2] per-todo push crashed "
                        f"(non-fatal) project={_pid[:14]}: {_pe}",
                        flush=True,
                    )
        except Exception as _pp_err:
            print(
                f"[pipeline-v2] per-todo push block crashed "
                f"(non-fatal): {_pp_err}",
                flush=True,
            )

        # ── Phase 5: L2 layer-checkpoint build ──────────────────────
        # If this todo closed out a DAG layer (Phase 4 v1 persisted
        # the layer plan to v2.dag), fire an affected-module L2 build
        # for the projects this layer touched. Catches breaks at the
        # LAYER boundary instead of waiting for the much-later finalize.
        #
        # In today's serial execution, a "layer" is often just 1 todo,
        # so this fires at every todo boundary for project-overlap-free
        # specs. When Phase 4 v2 ships parallel layer execution, this
        # same hook fires once per layer instead of once per todo.
        #
        # Flag-gated; off by default.
        # On L2 failure: log loudly + skip advance/finalize. The
        # spec stays in `executing` so the customer sees the failure
        # via the regular failure-handler path (cascade-abort, retry
        # budget) rather than silently advancing onto broken code.
        _layer_build_failed = False
        try:
            from v2 import affected_build as _ab
            _v2_for_ab = _v2_data_from_session(session) or {}
            _dag_payload = _v2_for_ab.get("dag")
            _spec_todos_for_ab = []
            try:
                from v2.spec import list_todos_for_spec as _ltfs
                _spec_id_for_ab = (
                    (session.get("data") or {}).get("spec_id")
                    or _v2_for_ab.get("spec_id")
                    or ""
                )
                if _spec_id_for_ab:
                    _spec_todos_for_ab = _ltfs(_spec_id_for_ab) or []
            except Exception:
                _spec_todos_for_ab = []

            _decision = _ab.should_fire_layer_checkpoint(
                current_todo_idx=idx,
                dag_payload=_dag_payload,
                completed_todos=_v2_for_ab.get("completed_todos") or [],
                todos=_spec_todos_for_ab,
            )
            if _decision.fire:
                _spec_id_for_pool = _resolve_spec_id_for_pool(session) or ""
                all_projects_lc = _sp._load_projects_json("projects") or {}

                # ── Phase 6: L2→L3 escalation policy ────────────────
                # Layer-checkpoint fired (Phase 5). Check the policy
                # table: is ANY trigger (risk=critical, auth/routing/
                # migration/dep/build-config file change, file/todo
                # threshold, final layer) hit? If yes → L3 (build ALL
                # projects with commits, not just affected); else L2.
                # Phase 6 is flag-gated and defaults to L2 if off.
                from v2 import build_policy as _bp
                _is_final_layer = (
                    _decision.layer_index is not None
                    and _decision.layer_index >= (
                        (_dag_payload or {}).get("critical_path_length", 0) - 1
                    )
                )
                # Count todos integrated since last L3 from a lightweight
                # counter persisted in v2 state.
                _todos_since_l3 = int(
                    _v2_for_ab.get("todos_since_last_l3", 0) or 0
                )
                _policy = _bp.should_escalate_to_full_build(
                    layer_node_ids=_ab.layer_node_ids(
                        _decision.layer_index, _dag_payload,
                    ),
                    todos=_spec_todos_for_ab,
                    todos_integrated_since_last_l3=_todos_since_l3,
                    is_final_layer=_is_final_layer,
                )
                # If L3 escalation requested → build EVERY project the
                # spec has touched so far (union over all completed
                # todos), not just the ones in this layer.
                if _policy.tier == "L3":
                    _l3_pids: list[str] = []
                    _l3_seen: set[str] = set()
                    for _t in _spec_todos_for_ab:
                        _data = (_t or {}).get("data") or {}
                        _pids = (
                            _data.get("edit_project_ids")
                            or (_t or {}).get("project_ids")
                            or []
                        )
                        if not isinstance(_pids, list):
                            continue
                        for _p in _pids:
                            if (isinstance(_p, str)
                                    and _p.strip()
                                    and _p not in _l3_seen):
                                _l3_seen.add(_p)
                                _l3_pids.append(_p)
                    _projects_to_build = _l3_pids or list(_decision.affected_projects)
                    print(
                        f"[pipeline-v2] Phase 6 L3 ESCALATION: "
                        f"layer={_decision.layer_index} "
                        f"triggers={_policy.matched_triggers} "
                        f"projects_to_build={_projects_to_build} "
                        f"sid={sid[:12]}",
                        flush=True,
                    )
                else:
                    _projects_to_build = list(_decision.affected_projects)
                    print(
                        f"[pipeline-v2] Phase 5 L2 layer-checkpoint: "
                        f"layer={_decision.layer_index} "
                        f"affected_projects={_projects_to_build} "
                        f"is_critical={_decision.is_critical} "
                        f"sid={sid[:12]}",
                        flush=True,
                    )
                # Fire per-project preflights in PARALLEL (each is
                # independent — same pattern as the parallel finalize
                # from commit 1620d02). On any failure, mark layer
                # build failed; downstream handler skips advance.
                async def _run_one_project_l2(_pid: str):
                    _proj = all_projects_lc.get(_pid) or {}
                    # Honor the customer toggle for the mid-spec layer build
                    # too — same gate as finalize. When off, the layer is
                    # considered "passed" (no build evidence collected).
                    from v2.preflight_policy import is_preflight_enabled  # noqa: PLC0415
                    if not is_preflight_enabled(
                        project=_proj,
                        tenant_id=_proj.get("tenant_id", "")
                        or session.get("tenant_id", "")
                        or "",
                    ):
                        print(
                            f"[pipeline-v2] L2 layer-build skipped (customer toggle) "
                            f"project={_pid[:14]} spec={_spec_id_for_pool[:14]}",
                            flush=True,
                        )
                        return True, ""
                    return await _lheavy_run_preflight(
                        spec_id=_spec_id_for_pool,
                        project_id=_pid,
                        project=_proj,
                    )
                if _spec_id_for_pool:
                    # 2026-09-30 (OOM-wedge fix): each per-project L2
                    # preflight runs a real build (clone + compile) — a
                    # HEAVY branch. Cap/serialize under memory pressure
                    # via the governor; fail open on timeout / when OFF.
                    from v2.parallel_governor import MemoryGovernor  # noqa: PLC0415

                    _l2_gov = MemoryGovernor(
                        cap=len(_projects_to_build), name="l2_build")

                    async def _run_l2_governed(_p):
                        async with _l2_gov.admit():
                            return await _run_one_project_l2(_p)

                    _l2_results = await asyncio.gather(
                        *[_run_l2_governed(p) for p in _projects_to_build],
                        return_exceptions=True,
                    )
                    _l2_failures: list[str] = []
                    for _pid, _res in zip(_projects_to_build, _l2_results):
                        if isinstance(_res, BaseException):
                            _l2_failures.append(f"{_pid}: {type(_res).__name__}: {str(_res)[:120]}")
                        else:
                            _ok, _err = _res
                            if not _ok:
                                _l2_failures.append(f"{_pid}: {(_err or '')[:200]}")
                    if _l2_failures:
                        _layer_build_failed = True
                        print(
                            f"[pipeline-v2] Phase 5/6 {_policy.tier} layer "
                            f"{_decision.layer_index} build FAILED on "
                            f"{len(_l2_failures)} project(s): "
                            + "; ".join(_l2_failures[:3]),
                            flush=True,
                        )

                        # ── Phase 7 wire-in (2026-05-19) ──
                        # Bisect each failed project's commits in this
                        # layer to identify the single bad todo. On
                        # success, the bad commit's `git revert` stays
                        # on the integration branch and the other todos
                        # remain integrated — caller halts advance to
                        # avoid running subsequent layers on a known-bad
                        # base, but the integration branch is left in
                        # the cleanest recoverable state.
                        #
                        # . When
                        # off, behavior is unchanged: whole layer is
                        # reported as failed and the existing customer
                        # message + halt fires (no bisect, no revert).
                        from v2 import failure_isolation as _fi
                        _phase7_isolation_summary: list[str] = []
                        try:
                            from claude_runner import safe_run as _safe_run
                            # Map each failed project to its
                            # (todo_idx, commit_sha) pairs in this
                            # layer. Commits come from the per-todo
                            # milestones in completed_todos.
                            _v2_for_fi = _v2_data_from_session(session) or {}
                            _layer_node_ids_set = set(_ab.layer_node_ids(
                                _decision.layer_index, _dag_payload,
                            ))
                            _layer_completions = [
                                ct for ct in (_v2_for_fi.get("completed_todos") or [])
                                if isinstance(ct, dict) and ct.get("idx") in _layer_node_ids_set
                            ]
                            # Failed-project ids — strip the
                            # "pid: error" prefix the _l2_failures
                            # list uses for log formatting.
                            _failed_pids = []
                            for _entry in _l2_failures:
                                _pid_part = (_entry or "").split(":", 1)[0].strip()
                                if _pid_part and _pid_part not in _failed_pids:
                                    _failed_pids.append(_pid_part)
                            for _failed_pid in _failed_pids:
                                _commits: list[tuple[int, str]] = []
                                for _ct in _layer_completions:
                                    for _m in (_ct.get("milestones") or []):
                                        if (isinstance(_m, dict)
                                                and _m.get("project_id") == _failed_pid
                                                and _m.get("commit_sha")):
                                            _commits.append(
                                                (int(_ct["idx"]), str(_m["commit_sha"]))
                                            )
                                if not _commits:
                                    continue
                                _ws_path = _ws_pool.workspace_path(
                                    spec_id_for_pool, _failed_pid,
                                )

                                async def _build_for_pid(_pid_l=_failed_pid):
                                    _ok_l, _err_l = await _lheavy_run_preflight(
                                        spec_id=spec_id_for_pool,
                                        project_id=_pid_l,
                                        project=all_projects_lc.get(_pid_l) or {},
                                    )
                                    return (bool(_ok_l), str(_err_l or ""))

                                _iso = await _fi.bisect_layer_via_revert(
                                    cwd=_ws_path,
                                    layer_todo_commits=_commits,
                                    build_fn=_build_for_pid,
                                    run_git=lambda argv, cwd, ds: _safe_run(
                                        argv, cwd=cwd, deadline_seconds=ds,
                                    ),
                                )
                                if _iso.ok and _iso.culprit_idx is not None:
                                    print(
                                        f"[pipeline-v2] Phase 7 isolated "
                                        f"culprit on project={_failed_pid[:14]}: "
                                        f"todo_idx={_iso.culprit_idx} "
                                        f"bad_sha={_iso.culprit_sha[:8]} "
                                        f"revert={_iso.revert_sha[:8]} "
                                        f"kept={_iso.kept}",
                                        flush=True,
                                    )
                                    _phase7_isolation_summary.append(
                                        f"{_failed_pid[:18]}: todo {_iso.culprit_idx + 1} reverted"
                                    )
                                elif _iso.ok and _iso.culprit_idx is None:
                                    print(
                                        f"[pipeline-v2] Phase 7 combo failure "
                                        f"on project={_failed_pid[:14]}: no "
                                        f"single revert turned build green",
                                        flush=True,
                                    )
                                elif _iso.skipped:
                                    print(
                                        f"[pipeline-v2] Phase 7 skipped "
                                        f"project={_failed_pid[:14]}: "
                                        f"{_iso.skip_reason}",
                                        flush=True,
                                    )
                                else:
                                    print(
                                        f"[pipeline-v2] Phase 7 errored "
                                        f"project={_failed_pid[:14]}: "
                                        f"{(_iso.error or '')[:200]}",
                                        flush=True,
                                    )
                        except Exception as _fi_err:
                            print(
                                f"[pipeline-v2] Phase 7 hook crashed "
                                f"(non-blocking; falling through to "
                                f"whole-layer fail): "
                                f"{type(_fi_err).__name__}: {_fi_err}",
                                flush=True,
                            )

                        _customer_tail = ""
                        if _phase7_isolation_summary:
                            _customer_tail = (
                                " I identified the specific broken changes "
                                "and reverted them — "
                                + "; ".join(_phase7_isolation_summary[:3])
                                + "."
                            )
                        await _safe_send(
                            wa_send, phone,
                            _progress.say(session, "build_broke", layer=_decision.layer_index)
                            + _customer_tail,
                            channel, chat_id,
                        )
                    else:
                        print(
                            f"[pipeline-v2] Phase 5/6 {_policy.tier} layer "
                            f"{_decision.layer_index} build PASSED across "
                            f"{len(_projects_to_build)} project(s)",
                            flush=True,
                        )
                        # On L3 success: reset the todos-since-last-L3
                        # counter so Phase 6's scope-based trigger doesn't
                        # immediately re-fire on the next layer.
                        # On L2 success: increment counter for the layer's
                        # todos so the gap-based trigger can eventually fire.
                        try:
                            _v2_to_update = _v2_data_from_session(session) or {}
                            if _policy.tier == "L3":
                                _v2_to_update["todos_since_last_l3"] = 0
                            else:
                                _v2_to_update["todos_since_last_l3"] = (
                                    int(_v2_to_update.get(
                                        "todos_since_last_l3", 0
                                    ) or 0)
                                    + len(_ab.layer_node_ids(
                                        _decision.layer_index, _dag_payload,
                                    ))
                                )
                            _v2_persist(sid, _v2_to_update, session=session)
                        except Exception as _cnt_err:
                            print(
                                f"[pipeline-v2] todos_since_last_l3 update "
                                f"failed (non-fatal): {_cnt_err}",
                                flush=True,
                            )
                else:
                    print(
                        f"[pipeline-v2] Phase 5 skipped — no spec_id for "
                        f"pool OR workspace pool disabled (sid={sid[:12]})",
                        flush=True,
                    )
            else:
                # Don't spam logs for "flag off" — that's the common case.
                if _decision.reason != "flag_off":
                    print(
                        f"[pipeline-v2] Phase 5 not firing for todo "
                        f"{idx + 1}/{total}: {_decision.reason}",
                        flush=True,
                    )
        except Exception as _ab_err:
            print(
                f"[pipeline-v2] Phase 5 hook crashed (non-blocking): "
                f"{type(_ab_err).__name__}: {_ab_err}",
                flush=True,
            )

        # When L2 layer build failed, halt advance/finalize. The session
        # stays in spec_executing_parallel; existing recovery + cascade
        # paths will surface the failure to the customer in the standard
        # way (no special "layer build failed" terminal state in v1).
        if _layer_build_failed:
            return

        # ── Phase 4 v1: DAG-aware advancement ──
        # Consult the DAG layers (persisted at spec start) to pick the
        # NEXT todo in topological order. When a DAG is present, this
        # walks layer-by-layer so the L2 layer-checkpoint hook above
        # fires AFTER the last todo of each layer (Phase 5) and the L3
        # full-build policy (Phase 6) can decide whether to escalate.
        # When DAG missing/empty/single-layer, _next_idx_from_dag falls
        # back to idx+1 so legacy behavior is preserved exactly.
        _v2_for_next = _v2_data_from_session(session) or {}
        _next_idx = _next_idx_from_dag(_v2_for_next, idx)
        if _next_idx is not None:
            print(
                f"[pipeline-v2] todo idx={idx} done — DAG-advancing to "
                f"idx={_next_idx} (total={total}, sid={sid[:12]})",
                flush=True,
            )
            await _kickoff_todo_v2(
                session=session, spec=spec, idx=_next_idx,
                feedback="", wa_send=wa_send,
            )
        else:
            print(
                f"[pipeline-v2] todo idx={idx} done — LAST in DAG, "
                f"finalizing (sid={sid[:12]})",
                flush=True,
            )
            await _finalize_per_todo_pipeline_v2(session=session, wa_send=wa_send)
        return

    # ── 2026-05-16 incident fix: cascade-abort ──────────────────────
    # If we've seen N consecutive failures with the same root cause,
    # short-circuit the whole spec. The customer's 10-todo SCORM task
    # logged the SAME `CloneFailedPermanently`/`PullAuthError` across
    # 7 milestones before giving up — money thrown after bad on a
    # broken-infra failure that wasn't going to fix itself.
    v2 = _v2_data_from_session(session)
    # Phase E: E8 — classify on the whole result so dict-only failures
    # (empty top-level error but populated milestone-level error /
    # blocked_reason / no_diff_reason) still get a known cause.
    _cause = _classify_todo_result_cause(todo_result)
    if _manual.runtime_detect(todo, todo_result, session=session, spec=spec):
        _cause = "manual_settings"  # outside the code: no cascade, no retry (below)
    # ── 2026-05-18 (Phase B: B6) ──
    # Pre-fix: read `recent_failure_causes`, append in Python, write
    # back. Two concurrent failing milestones each read the same
    # starting list, each appended their entry locally, each wrote
    # their version → last-writer-wins, one failure lost. Cascade-
    # abort then missed the streak and the spec burned its retry
    # budget on a doomed task. New path: SQL atomic append via
    # `jsonb_set + ||`, returning the post-append list so the
    # cascade check still sees ground truth.
    _recent_causes = _atomic_append_recent_failure_cause(sid, idx, _cause)
    if not _recent_causes:
        # Fallback for tests / DB blip: in-memory append + persist.
        _recent_causes = list(v2.get("recent_failure_causes") or [])
        _recent_causes.append({"idx": idx, "cause": _cause})
        _recent_causes = _recent_causes[-50:]
        v2["recent_failure_causes"] = _recent_causes
        _v2_persist(sid, v2, session=session)

    _CASCADE_THRESHOLD = 3
    # `executor_no_writes` is classified for VISIBILITY (honest customer blurb +
    # a preserved failure_cause for SISA via exhaustion_error) but deliberately
    # does NOT arm cascade-abort: cascade cancels the spec's REMAINING (possibly
    # independent) todos, and after the cross-model retry fix the 3 attempts
    # already run on 3 different models — letting a no-write todo exhaust and
    # ADVANCE (its prior `unknown` behaviour) is the conservative choice.
    # Escalating no-writes to a whole-spec kill is a separate, deliberate call.
    # (2026-10-14, spec_984af46a0.)
    if _cause not in ("unknown", "executor_no_writes", "executor_docs_only", "clarification_budget_exhausted", "manual_step", "manual_settings"):
        # ── 2026-05-18 (Phase C: C2) ──
        # (clarification_budget_exhausted is exempt like executor_no_writes: it's
        # a per-todo "stop re-asking" fail, not evidence the whole spec is doomed;
        # cancelling sibling todos over it would be the wrong call.)
        # Pre-fix: `_recent_causes[-_CASCADE_THRESHOLD:]` looked at the
        # last N entries blindly. A single transient `unknown`
        # classification interleaved in an otherwise-identical streak
        # (e.g. [auth, auth, unknown, auth, auth]) broke the `all()`
        # check → cascade never aborted → spec burned its budget on
        # the real auth failure. Filter unknowns out of the window
        # so transient blips don't shield the underlying root cause.
        _known_causes = [c for c in _recent_causes if c.get("cause") != "unknown"]
        _last_n = _known_causes[-_CASCADE_THRESHOLD:]
        if (
            len(_last_n) >= _CASCADE_THRESHOLD
            and all(c["cause"] == _cause for c in _last_n)
        ):
            print(
                f"[pipeline-v2] CASCADE-ABORT — {_CASCADE_THRESHOLD} consecutive "
                f"failures with cause={_cause!r} (sid={sid[:12]} idx={idx}). "
                f"Refusing to burn more LLM rounds on a doomed task.",
                flush=True,
            )
            # Customer-facing message: ONE clear blocker, not N noisy errors.
            _customer_blurb = _CASCADE_CUSTOMER_BLURB.get(
                _cause, f"the same kind of problem ({_cause}) "
                "keeps blocking every todo",
            )
            await _safe_send(
                wa_send, phone,
                _fcopy.cascade_message(_cause, _CASCADE_THRESHOLD, total - idx - 1) or (
                    f"🛑 Stopped after {_CASCADE_THRESHOLD} consecutive failures "
                    f"with the same root cause — {_customer_blurb}.\n\n"
                    f"Remaining {total - idx - 1} todo(s) skipped. Fix the "
                    f"underlying issue and send the task again; the previously "
                    f"completed todos are still committed."
                ),
                channel, chat_id,
            )
            # Mark remaining milestones cancelled so the admin panel +
            # cost rollup + finalize-gate reflect ground truth.
            try:
                from v2.cancellation import (  # noqa: PLC0415
                    cascade_cancel_to_milestones as _cc_cancel,
                )
                spec_id_cascade = (
                    (session.get("data") or {}).get("spec_id")
                    or v2.get("spec_id")
                    or ""
                )
                _cc_cancel(
                    spec_id_cascade,
                    reason=f"cascade_abort:{_cause}",
                )
            except Exception as _cc_err:
                # ── 2026-05-18 (Phase E: E14) ──
                # Pre-fix: bare `except Exception: pass` swallowed
                # cascade-cancel failures. If the SQL failed (e.g.
                # JSONB injection from a quote-containing reason —
                # also fixed in Phase E:#9), milestones stayed non-
                # terminal → recovery agent picked them up minutes
                # later → re-fired the doomed todo the cascade-abort
                # was supposed to stop. Log + flip session state to
                # 'failed' so recovery doesn't pick it up regardless.
                print(
                    f"[pipeline-v2] cascade-abort cascade_cancel FAILED "
                    f"(sid={sid[:12]} spec={spec_id_cascade[:14]}): "
                    f"{type(_cc_err).__name__}: {str(_cc_err)[:200]} — "
                    f"flipping session state to 'failed' as safety net",
                    flush=True,
                )
                try:
                    import db as _db_cc_fb  # noqa: PLC0415
                    with _db_cc_fb.get_cursor() as _cur_cc_fb:
                        _cur_cc_fb.execute(
                            "UPDATE v2_sessions SET state='failed', "
                            "updated_at=NOW() WHERE id=%s "
                            "AND state NOT IN ('completed','failed','cancelled','expired')",
                            (sid,),
                        )
                except Exception as _state_err:
                    print(
                        f"[pipeline-v2] cascade-abort state flip ALSO "
                        f"failed: {_state_err} — milestones may be "
                        f"re-fired by recovery sweep",
                        flush=True,
                    )
            # Drive straight to finalize — the DB gate there will
            # render the final summary now that we've cancelled the
            # remaining milestones.
            await _finalize_per_todo_pipeline_v2(session=session, wa_send=wa_send)
            return

    # ── Auto-retry on failure (founder rule 2026-05-10) ──────────────
    # No customer-visible "todo failed". Retry up to MAX_ATTEMPTS,
    # passing the previous error as feedback so the executor knows
    # what to address. After exhaustion: silently advance to the next
    # todo. Finalize summarizes succeeded/exhausted at spec end.
    #
    # ── 2026-05-18 (Phase C: C10) ──
    # Was a hardcoded `3` here (duplicated as `_MAX_ATTEMPTS_FOR_STALL`
    # in recovery_agent.py:309, 661). Now tunable via env so operators
    # can run a heavier retry profile for flaky third-party deps
    # without a code deploy, AND so recovery_agent's view stays
    # consistent with the live pipeline.
    MAX_ATTEMPTS = int(os.getenv("SQ_MAX_ATTEMPTS_PER_TODO", "3") or 3)
    auto_retries = dict(v2.get("auto_retry_count") or {})
    cur_attempts = _sp._vs.attempts_now(int(auto_retries.get(str(idx), 1)), todo_result, MAX_ATTEMPTS)  # same planner answer twice → stop
    if _cause == "manual_settings":
        cur_attempts = MAX_ATTEMPTS
        _manual.register(v2, todo_result)
    from v2.agents.exhaustion_error import exhaustion_error, stash_last_real_error  # noqa: PLC0415
    v2["last_real_error_per_todo"] = stash_last_real_error(v2.get("last_real_error_per_todo"), idx, todo_result.get("error"), _classify_failure_cause)  # SISA 2026-09-23: keep the real cause off the 'unknown' pile
    _budget_used = sum(
        max(0, int(v) - 1) for v in auto_retries.values()
    )
    _budget_remaining = max(0, 6 - _budget_used)
    if cur_attempts < MAX_ATTEMPTS and _budget_remaining == 0:
        print(
            f"[pipeline-v2] RETRY BUDGET EXHAUSTED — used={_budget_used}/"
            f"{6} (sid={sid[:12]} idx={idx}). Not retrying "
            f"this todo. Future failed todos will also skip retry.",
            flush=True,
        )
        await _safe_send(wa_send, phone, _progress.say(
            session, "retry_budget_used", used=_budget_used, limit=6, idx=idx, total=total),
            channel, chat_id)
        # Force the retry counter so the next branch falls into the
        # "exhausted" path that records + advances.
        cur_attempts = MAX_ATTEMPTS

    if cur_attempts < MAX_ATTEMPTS and not todo_result.get("manual_step"):  # manual step: never retried
        next_attempt = cur_attempts + 1
        # Reset state same way the customer-feedback retry path does:
        # pop this attempt from completed_todos, revert per-project
        # branches to end-of-prev-todo, reset milestones to 'planning'.
        completed = list(v2.get("completed_todos") or [])
        if completed and completed[-1].get("idx") == idx:
            completed.pop()
        branches_at_prev = _branches_at_end_of_idx(completed)
        # Phase C: C7 — also rebuild last_good_sha_per_project from
        # completed_todos so a subsequent reset_to_sha doesn't target
        # a SHA from a different branch line.
        last_good_at_prev = _last_good_sha_at_end_of_idx(completed)
        v2["completed_todos"] = completed
        v2["branches_per_project"] = _dict_to_pairs(branches_at_prev)
        v2["last_good_sha_per_project"] = _dict_to_pairs(last_good_at_prev)
        auto_retries[str(idx)] = next_attempt
        v2["auto_retry_count"] = auto_retries
        _v2_persist(sid, v2, session=session)
        try:
            spec_id_for_pool = _resolve_spec_id_for_pool(session)
            if not spec_id_for_pool:
                raise RuntimeError("spec_id unresolved — refusing retry-reset at session_id path")
            last_good_map = _pairs_to_dict(v2.get("last_good_sha_per_project") or [])
            branches_map = _pairs_to_dict(v2.get("branches_per_project") or [])
            _projects_reset = _sp._load_projects_json("projects") or {}
            # Reset every project the failed todo touched
            todo_id_failed = v2["todo_ids"][idx] if idx < len(v2.get("todo_ids", [])) else ""
            from v2.spec import list_milestones_for_todo as _lmt  # noqa: PLC0415
            for m in _lmt(todo_id_failed) or []:
                pid_to_reset = m.get("project_id") or ""
                if not pid_to_reset:
                    continue
                ws_path = _ws_pool.workspace_path(spec_id_for_pool, pid_to_reset)
                sha_target = last_good_map.get(pid_to_reset, "")
                if sha_target and _ws_pool.has_existing_checkout(ws_path):
                    # Known good SHA + intact workspace — cheap local reset.
                    _ws_pool.reset_to_sha(ws_path, sha_target)
                    continue
                # No recorded SHA, or the workspace is missing/corrupt.
                # Recover from the remote branch — earlier completed
                # todos pushed their work there.
                branch_for_pid = (branches_map.get(pid_to_reset) or "").strip()
                recovered = False
                if branch_for_pid:
                    recovered = await _lheavy_ensure_workspace(
                        spec_id=spec_id_for_pool,
                        project_id=pid_to_reset,
                        project=_projects_reset.get(pid_to_reset) or {},
                        branch=branch_for_pid,
                        force=True,
                    )
                if not recovered:
                    # Genuine first-todo failure (remote branch never
                    # existed) — nothing accumulated to preserve, so a
                    # clean slate for a fresh clone is correct here.
                    await asyncio.to_thread(_ws_pool.cleanup_workspace, spec_id_for_pool, pid_to_reset, exclude_todo_id=todo_id_failed)
        except Exception as _rs_err:
            print(
                f"[pipeline-v2] L-heavy retry workspace reset failed "
                f"(non-fatal — executor will re-clone if dir is empty): "
                f"{_rs_err}",
                flush=True,
            )

        # Reset this todo's milestones from 'complete' back to 'planning'
        # so _kickoff_todo_v2 doesn't skip them as already-done.
        # ── 2026-05-18 (Phase E: E5) ──
        # Pre-fix: the inner `_ums` call was wrapped in bare
        # `except Exception: pass`. If the status reset failed (DB
        # blip, schema mismatch), the new _kickoff_todo_v2 found
        # milestones still in `complete` and SKIPPED them entirely —
        # retry kicked off with nothing to iterate → silent finalize
        # with the customer's revise feedback dropped. Now: log + flip
        # `_retry_reset_failed` so we abort the retry instead of
        # advancing into a silent no-op.
        _retry_reset_failed = False
        try:
            from v2.spec import (  # noqa: PLC0415
                list_milestones_for_todo as _lmt,
            )
            from v2.spec import (
                update_milestone_status as _ums,
            )
            todo_id = v2["todo_ids"][idx]
            for m in _lmt(todo_id) or []:
                if (m.get("status") or "").lower() == "complete":
                    try:
                        _ums(m["id"], status="planning", error="")
                    except Exception as _ms_reset_err:
                        print(
                            f"[pipeline-v2] retry milestone-reset failed "
                            f"for mid={m.get('id', '?')[:12]}: "
                            f"{type(_ms_reset_err).__name__}: "
                            f"{str(_ms_reset_err)[:200]}",
                            flush=True,
                        )
                        _retry_reset_failed = True
                _cr.mark_contract_redo_replan(m.get("id") or "", todo_result.get("error"))   # every milestone re-plans on a contract redo (DAG parity, 2026-09-06)
        except Exception as _imp_err:
            print(
                f"[pipeline-v2] retry milestone-reset import failed: "
                f"{_imp_err}",
                flush=True,
            )
            _retry_reset_failed = True
        if _retry_reset_failed:
            # Skip kickoff — the milestones we couldn't reset would be
            # treated as already-done by the new attempt and the retry
            # would silently no-op (customer thinks "retrying" but
            # nothing runs). Fail loud so finalize summarizes correctly.
            print(
                f"[pipeline-v2] retry ABORTED for todo {idx + 1}/{total} "
                f"— milestone-reset failures would cause silent no-op",
                flush=True,
            )
            # Drive to finalize via the standard exhausted path.
            await _finalize_per_todo_pipeline_v2(session=session, wa_send=wa_send)
            return

        # Internal log only — retry happens behind the scenes per the
        # original 2026-05-10 founder rule documented above ("No
        # customer-visible 'todo failed'"). The customer-facing
        # "⚙️ Todo X/N hit a snag — retrying" message that lived here
        # was added in violation of that rule and was creating noise
        # every time the auto-retry mechanism did its job. Removed
        # 2026-05-18 per founder reconfirm. Customer sees the FINAL
        # outcome only — either Done on a later attempt or the
        # exhausted-summary at spec finalize.
        print(
            f"[pipeline-v2] todo {idx + 1}/{total} attempt {cur_attempts}/"
            f"{MAX_ATTEMPTS} failed — auto-retrying SILENTLY "
            f"(sid={sid[:12]})",
            flush=True,
        )
        _retry_err = (todo_result.get("error") or "(no error message)")
        retry_feedback = _retry_feedback(cur_attempts + 1, _retry_err)   # DAG parity: contract/coherence redo → the directive WHOLE; root-cause-targeted otherwise
        _cr.drop_conversations_for_redo(prev_error=_retry_err, spec_id=_resolve_spec_id_for_pool(session),  # serial conversation drop on a redo (DAG's `contract_` trigger, mirrored)
                                        project_ids=todo.get("project_ids") or [], ws_pool=_ws_pool)
        # ── 2026-07-11 (spec_edf2db40): make a PLAN_VERIFY_FAILED retry
        # CORRECTIVE, not generic. Pre-fix the retry just said "try a
        # different approach", so the planner re-hallucinated the SAME
        # nonexistent files 3× and the spec failed. Now: name the exact
        # missing files, forbid inventing paths, and point back at
        # discovery's grounded root cause so the retry converges.
        # ── 2026-07-12: corrective retry for a verbatim-spec violation —
        # tell the executor exactly which pasted identifiers it renamed.
        if _cr.is_contract_redo(_retry_err):
            _v2_log().info("serial_retry_contract_redo", todo=idx + 1)   # the directive stays WHOLE — the generic overrides below never clip it
        elif "clarification_budget_exhausted" in _retry_err.lower():
            # 2026-10-15 (spec_e4a920d5): keep the build-don't-ask directive from
            # `_retry_feedback` WHOLE. The exhaust error embeds up to 150 chars of
            # the customer's question, so an English question containing "do not
            # exist" would otherwise fall into the plan_verify arm below and
            # clobber the directive with the wrong "you cited files that DO NOT
            # EXIST" guidance. Pin it like the contract-redo arm above.
            _v2_log().info("serial_retry_clar_exhausted", todo=idx + 1)
        elif "verbatim_spec_violation" in _retry_err.lower():
            retry_feedback = (
                "AUTO-RETRY — your previous delivery RENAMED identifiers the "
                "customer pasted literally. " + _retry_err[:600]
                + " — Re-apply the change using the customer's EXACT names "
                "and types (same casing, same spelling, same nullability). "
                "Do not \"improve\" their naming; their code depends on it. "
                "Rename the columns/properties you added to match verbatim."
            )
        elif "0 file changes" in _retry_err.lower():
            # ── 2026-07-19 (spec_9d7ece67): corrective retry for a stale-
            # memory zero-edit submission. A deploy killed the prior attempt;
            # its edits were rolled back, but the PERSISTENT CONVERSATION
            # still says "I made the edits" — so the retry submitted
            # 'complete' with 0 files, 3×, purely from remembered state.
            # Generic "try a different approach" can't fix a false belief;
            # name it.
            retry_feedback = (
                "AUTO-RETRY — your previous attempt submitted 'complete' "
                "with ZERO file edits and was rejected. IMPORTANT: any edits "
                "you remember making earlier in this conversation were "
                "ROLLED BACK — the working tree is clean and contains none "
                "of your changes for this task. Do not trust remembered "
                "edits. Read the target files fresh from disk, make the "
                "actual edits with the editing tools, and submit complete "
                "only after the diff shows your changes. Only if you verify "
                "ON DISK that the committed code already satisfies this task, "
                "reply NO_CHANGES_NEEDED: <why> [evidence: path/to/file.ext:L10-40] "
                "— cite the repo-relative file plus the line range (or a "
                "symbol defined in it) that proves it; the citation is "
                "checked against the real files."
            )
        elif "plan_verify_failed" in _retry_err.lower() or \
                "do not exist" in _retry_err.lower():
            _rc_hint = ""
            try:
                _sd = session.get("data") if isinstance(session, dict) else {}
                _rc2 = (_sd or {}).get("discovery_root_cause") or {}
                if isinstance(_rc2, dict) and _rc2.get("file"):
                    _rc_hint = (
                        " The GROUNDED root cause is in `"
                        + str(_rc2.get("file"))
                        + (f":{_rc2.get('line')}" if _rc2.get("line") else "")
                        + "` — anchor there."
                    )
            except Exception:  # noqa: BLE001
                _rc_hint = ""
            retry_feedback = (
                "AUTO-RETRY — your previous plan cited files that DO NOT "
                "EXIST in this repo and was rejected. Error: "
                + _retry_err[:800]
                + " — Do NOT invent file paths. If the error names 'closest "
                "REAL files', PLAN AGAINST THOSE. Otherwise read_file / list "
                "the repo to confirm every file you cite exists before planning."
                + _rc_hint
            )
        retry_feedback = _zcr.serial_retry(todo_result, cur_attempts, _zc_ws_paths(session, todo), retry_feedback)
        await _kickoff_todo_v2(
            session=session, spec=spec, idx=idx, feedback=retry_feedback,
            wa_send=wa_send,
        )
        return

    # Exhausted MAX_ATTEMPTS — record + advance silently. Finalize
    # surfaces the summary at spec end.
    print(f"[pipeline-v2] todo {idx + 1}/{total} EXHAUSTED {MAX_ATTEMPTS} attempts — advancing without customer interrupt (sid={sid[:12]})", flush=True)
    _exhaust_err = exhaustion_error(todo_result.get("error"), (v2.get("last_real_error_per_todo") or {}).get(str(idx)))
    v2.setdefault("completed_todos", []).append({
        "todo_id": v2["todo_ids"][idx] if idx < len(v2.get("todo_ids", [])) else "",
        "idx":     idx,
        # Both keys kept for compat — `attempt_no` is the canonical name
        # everywhere else, `attempts` is legacy on this single entry.
        "attempt_no": cur_attempts,
        "ok":      False,
        "error":   _exhaust_err,
        "attempts": cur_attempts,
    })
    _v2_persist(sid, v2, session=session)

    # ── 2026-07-19 (spec_ccea7931 + spec_9d7ece67): write the TERMINAL
    # milestone state on exhaustion. Pre-fix, an exhausted todo left its
    # milestones 'executing' → finalize REFUSED (non-terminal) → the
    # hung-claim recovery re-drove the SAME exhausted todo — an infinite
    # retry loop burning LLM spend until an operator broke it by hand
    # (twice today). Exhausted = failed, written here, always.
    try:
        _todo_id_exh = (
            v2["todo_ids"][idx] if idx < len(v2.get("todo_ids", [])) else ""
        )
        if _todo_id_exh:
            from v2.spec import (  # noqa: PLC0415
                list_milestones_for_todo as _lmt_exh,
            )
            from v2.spec import (
                update_milestone_status as _ums_exh,
            )
            from v2.states import MILESTONE_TERMINAL as _MT_EXH  # noqa: PLC0415
            for _m_exh in _lmt_exh(_todo_id_exh) or []:
                if (_m_exh.get("status") or "") not in _MT_EXH:
                    _ums_exh(_m_exh.get("id"), "failed", error=_exhaust_err)
    except Exception as _exh_ms_err:  # noqa: BLE001
        from observability.logging import get_logger as _gl_exh  # noqa: PLC0415
        _gl_exh("pipeline_v2").error(
            "exhausted.milestone_terminal_write_failed",
            error=str(_exh_ms_err)[:200])
    try:
        _spec_id_for_pool_advance = _resolve_spec_id_for_pool(session)
        if _spec_id_for_pool_advance:
            _last_good = _pairs_to_dict(v2.get("last_good_sha_per_project") or [])
            _todo_id_failed = (
                v2["todo_ids"][idx]
                if idx < len(v2.get("todo_ids", []))
                else ""
            )
            from v2.spec import list_milestones_for_todo as _lmt_adv  # noqa: PLC0415
            for m in _lmt_adv(_todo_id_failed) or []:
                _pid_adv = m.get("project_id") or ""
                if not _pid_adv:
                    continue
                _sha_adv = _last_good.get(_pid_adv, "")
                if _sha_adv:
                    _ws_adv = _ws_pool.workspace_path(
                        _spec_id_for_pool_advance, _pid_adv,
                    )
                    _ws_pool.reset_to_sha(_ws_adv, _sha_adv)
                else:
                    # No good SHA recorded for this project →
                    # nuke so next todo re-clones from origin.
                    await asyncio.to_thread(
                        _ws_pool.cleanup_workspace,
                        _spec_id_for_pool_advance, _pid_adv,
                    )
    except Exception as _adv_rs_err:
        print(
            f"[pipeline-v2] exhausted-advance workspace reset failed "
            f"(non-fatal — next todo may inherit bad state): "
            f"{_adv_rs_err}",
            flush=True,
        )

    # Phase 4 v1: DAG-aware advancement after exhausted-retry path.
    _v2_for_next = _v2_data_from_session(session) or {}
    _next_idx = _next_idx_from_dag(_v2_for_next, idx)
    if _next_idx is not None:
        await _kickoff_todo_v2(
            session=session, spec=spec, idx=_next_idx,
            feedback="", wa_send=wa_send,
        )
    else:
        await _finalize_per_todo_pipeline_v2(session=session, wa_send=wa_send)


# ═════════════════════════════════════════════════════════════════════
# Preview reply handler (v2) — dispatched from spec_pipeline.on_preview_reply
# ═════════════════════════════════════════════════════════════════════


async def on_preview_reply_v2(
    *,
    session: dict,
    text: str,
    wa_send: Callable,
    channel: str,
    chat_id: str,
) -> str:
    """Handle a customer reply to a per-todo preview prompt.

    Mirrors the legacy `spec_pipeline.on_preview_reply` logic but
    operates on `todo_pipeline_v2` instead of `serial_chain`.

    Intent dispatch:
      - approved → advance to next todo (or finalize if last)
      - feedback → re-run current todo with feedback (revert
                   per-project branches to end-of-prev-todo state)
      - cancel   → mark remaining todos cancelled, finalize
    """
    from v2.brain import classify_preview_reply  # noqa: PLC0415

    sid = session["id"]
    phone = session["phone"]
    spec_id = (session.get("spec_id") or "") or _v2_data_from_session(session).get("spec_id", "")

    classification = await classify_preview_reply(text)
    intent = classification.get("intent", "feedback")
    feedback = classification.get("feedback", text) if intent == "feedback" else ""

    print(
        f"[pipeline-v2] preview_reply sid={sid[:12]} intent={intent!r} "
        f"feedback_chars={len(feedback)}",
        flush=True,
    )

    v2 = _v2_data_from_session(session)
    if not v2 or v2.get("version") != "v2":
        await _safe_send(
            wa_send, phone,
            "⚠️ Could not find pending v2 preview chain — session may have expired.",
            channel, chat_id,
        )
        from . import session_manager  # noqa: PLC0415
        session_manager.update(sid, state=_sp.STATE_FAILED)
        return ""

    idx = int(v2.get("todo_idx", 0))
    total = int(v2.get("total", 0))

    # Re-fetch spec for downstream callers (kickoff_todo needs it).
    from v2.spec import get_spec  # noqa: PLC0415
    spec = get_spec(spec_id) if spec_id else None
    if not spec:
        await _safe_send(
            wa_send, phone,
            f"⚠️ Spec {spec_id[:12]} vanished — cannot continue.",
            channel, chat_id,
        )
        from . import session_manager  # noqa: PLC0415
        session_manager.update(sid, state=_sp.STATE_FAILED)
        return ""

    # ── cancel ───────────────────────────────────────────────────────
    if intent == "cancel":
        # Mark all remaining todos cancelled in the rollup.
        from v2.spec import list_milestones_for_todo, update_milestone_status  # noqa: PLC0415
        for cancel_idx in range(idx + 1, total):
            t_id = v2["todo_ids"][cancel_idx]
            for m in list_milestones_for_todo(t_id) or []:
                if (m.get("status") or "").lower() not in {"complete", "skipped", "cancelled", "failed"}:
                    update_milestone_status(m["id"], status="failed", error="cancelled by user")
        await _safe_send(
            wa_send, phone,
            f"❌ Cancelled. Remaining {total - idx - 1} todo(s) skipped.",
            channel, chat_id,
        )
        await _finalize_per_todo_pipeline_v2(session=session, wa_send=wa_send)
        return ""

    # ── approved ─────────────────────────────────────────────────────
    if intent == "approved":
        if v2.get("failure_pending"):
            # On approval after a failed todo: log the skip and advance.
            _skip_ids = v2.get("todo_ids") or []
            _skip_tid = _skip_ids[idx] if 0 <= idx < len(_skip_ids) else ""
            if _skip_tid:
                await _tm.set_status(session, spec.get("id", "") or "", _skip_tid, idx,
                                     _tm.SKIPPED, total=total, force=True)
            await _safe_send(
                wa_send, phone,
                f"⏭️ Skipping the failed todo — starting Todo {idx + 2}/{total}...",
                channel, chat_id,
            )
        else:
            await _safe_send(
                wa_send, phone,
                f"✅ Approved — starting Todo {idx + 2}/{total}...",
                channel, chat_id,
            )
        v2["failure_pending"] = False
        v2["failure_retry_idx"] = None
        # Phase 4 v1: DAG-aware advancement.
        _next_idx_pr = _next_idx_from_dag(v2, idx)
        v2["todo_idx"] = _next_idx_pr if _next_idx_pr is not None else (idx + 1)
        _v2_persist(sid, v2, session=session)

        # Schedule the next todo as a fire-and-forget task so we can
        # return the wa_send ack quickly. Phase E: E6 — routes through
        # `_safe_kickoff_task` so unhandled exceptions flip the session
        # to 'failed' instead of disappearing into "Task exception was
        # never retrieved" log noise.
        if _next_idx_pr is None:
            # No more todos — finalize directly.
            _safe_kickoff_task(
                session=session, spec=spec, idx=-1, feedback="",
                wa_send=wa_send, sid=sid, label="finalize-after-preview",
            )
        else:
            _safe_kickoff_task(
                session=session, spec=spec, idx=_next_idx_pr, feedback="",
                wa_send=wa_send, sid=sid, label=f"next-todo idx={_next_idx_pr}",
            )
        return ""

    # ── feedback ─────────────────────────────────────────────────────
    # Re-run the current todo with feedback. Revert per-project branch
    # tracker to end-of-prev-todo state so the retry's executor starts
    # from the pre-this-todo branches in each project. The previous
    # attempt's commits remain in git (just orphaned from the PR).
    completed = list(v2.get("completed_todos") or [])
    # The completed_todos list was appended with this attempt's result
    # in _kickoff_todo_v2; pop it before retrying so we don't double-
    # count and so the branches_per_project rebuild sees only confirmed
    # prior todos.
    if completed:
        completed.pop()
    branches_at_prev = _branches_at_end_of_idx(completed)
    # Phase C: C7 — also rebuild last_good_sha_per_project so the
    # workspace_pool reset block below targets the SHA from the kept
    # branch line, not from an abandoned later todo.
    last_good_at_prev = _last_good_sha_at_end_of_idx(completed)
    v2["completed_todos"] = completed
    # Persist as list-of-pairs so the deep-merge replaces the entire
    # tracker (revise scenarios MUST drop stale per-project entries
    # from the failed attempt — see _v2_persist docstring).
    v2["branches_per_project"] = _dict_to_pairs(branches_at_prev)
    v2["last_good_sha_per_project"] = _dict_to_pairs(last_good_at_prev)
    v2["failure_pending"] = False
    v2["failure_retry_idx"] = None
    # ── 2026-05-18 (Phase C: C1 + C8) ──
    # Revise = fresh attempt at THIS todo. Clear the prior retry-budget
    # state so the customer's revise gets a clean budget:
    #   C1: drop auto_retry_count[idx] (was permanently poisoned by
    #       earlier failed attempts on the same idx — successful retries
    #       elsewhere then ran out of budget for the FIRST failure).
    #   C8: drop recent_failure_causes entries for THIS idx so cascade-
    #       abort doesn't fire on the first new failure under the
    #       revised feedback (customer just told us to try again
    #       differently; trust them, reset the streak).
    _retries_after_revise = dict(v2.get("auto_retry_count") or {})
    _retries_after_revise.pop(str(idx), None)
    v2["auto_retry_count"] = _retries_after_revise
    _causes_after_revise = [
        c for c in (v2.get("recent_failure_causes") or [])
        if c.get("idx") != idx
    ]
    v2["recent_failure_causes"] = _causes_after_revise
    _v2_persist(sid, v2, session=session)

    # Reset the THIS todo's milestones back to 'planning' so
    # _kickoff_todo_v2's terminal-status filter doesn't skip them.
    # Without this reset, the previous "marked complete after exec"
    # step (added 2026-05-07 to fix M1-stuck-at-executing) leaves
    # the milestones in a status that the kickoff path treats as
    # done → retry kicks off but the milestone loop has nothing to
    # iterate → silent finalization. Customer reports "feedback did
    # nothing".
    #
    # 2026-05-18: ALSO clear `pr_url`, `pr_branch`, `commit_sha` from
    # the prior (rejected) attempt. Pre-fix these were left in place;
    # if the new kickoff died mid-flight, recovery_agent's "Case 1"
    # branch (pr_url != "" → mark complete) would inherit the stale
    # PR pointer and silently mark the revised milestone done,
    # ERASING the customer's revise feedback. `data.revised=true` is
    # set as a defensive marker so other resumer/recovery paths can
    # short-circuit Case-1-style "trust pr_url" inferences.
    try:
        import db  # noqa: PLC0415
        from v2.spec import (  # noqa: PLC0415
            list_milestones_for_todo as _lmt,
        )
        revise_todo_id = v2["todo_ids"][idx]
        for m in _lmt(revise_todo_id) or []:
            mid = m.get("id") or ""
            if not mid:
                continue
            try:
                with db.get_cursor() as cur:
                    cur.execute(
                        """
                        UPDATE milestones
                           SET status     = 'planning',
                               pr_url     = '',
                               pr_branch  = '',
                               commit_sha = '',
                               data       = COALESCE(data, '{}'::jsonb)
                                              || '{"revised": true, "last_error": ""}'::jsonb,
                               updated_at = NOW()
                         WHERE id = %s
                        """,
                        (mid,),
                    )
            except Exception as _r_err:
                print(
                    f"[pipeline-v2] revise reset failed for ms="
                    f"{mid[:12]}: {_r_err}",
                    flush=True,
                )
    except Exception as _imp_err:
        print(
            f"[pipeline-v2] could not reset milestones for revise: "
            f"{_imp_err}",
            flush=True,
        )
    try:
        _spec_id_revise = _resolve_spec_id_for_pool(session)
        if not _spec_id_revise:
            raise RuntimeError(
                "spec_id unresolved — refusing revise-reset at session_id path"
            )
        _last_good_map_revise = _pairs_to_dict(v2.get("last_good_sha_per_project") or [])
        _revise_todo_id = v2["todo_ids"][idx] if idx < len(v2.get("todo_ids", [])) else ""
        from v2.spec import list_milestones_for_todo as _lmt_revise  # noqa: PLC0415
        for _m in _lmt_revise(_revise_todo_id) or []:
            _pid_revise = _m.get("project_id") or ""
            if not _pid_revise:
                continue
            _sha_target_revise = _last_good_map_revise.get(_pid_revise, "")
            if not _sha_target_revise:
                # First-todo revise → nuke workspace so next attempt
                # re-clones cleanly from origin.
                await asyncio.to_thread(_ws_pool.cleanup_workspace, _spec_id_revise, _pid_revise)
                continue
            _ws_path_revise = _ws_pool.workspace_path(_spec_id_revise, _pid_revise)
            _ws_pool.reset_to_sha(_ws_path_revise, _sha_target_revise)
    except Exception as _rsv_err:
        print(
            f"[pipeline-v2] L-heavy revise workspace reset failed "
            f"(non-fatal — executor will re-clone if dir is empty): "
            f"{_rsv_err}",
            flush=True,
        )

    await _safe_send(
        wa_send, phone,
        f"🔁 Got it — retrying Todo {idx + 1}/{total} with your feedback...",
        channel, chat_id,
    )
    # Phase E: E6 — done-callback flips session state on unhandled
    # exception so the customer doesn't get stuck after a "🔁 Got it"
    # ack when the kickoff dies during DB/import/network setup.
    _safe_kickoff_task(
        session=session, spec=spec, idx=idx, feedback=feedback,
        wa_send=wa_send, sid=sid, label=f"revise idx={idx}",
    )
    return ""


# ═════════════════════════════════════════════════════════════════════
# Final rollup
# ═════════════════════════════════════════════════════════════════════


_FINALIZE_STAGE_PREFIX: dict[str, str] = {
    "preflight": "Build failed before push",
    "push":      "Could not push branch",
    "pr_open":   "Could not open PR",
}

# Bounded PR-open retry count (Layer A of the 2026-07-10 finalize
# PR-open zombie fix). Total attempts = 1 + this. Idempotent by
# construction: `_open_pr_after_final_approval` runs `_find_open_pr`
# FIRST, so a retry after a transient failure that actually opened the
# PR returns the existing PR — it never double-opens.
_PR_OPEN_MAX_RETRIES = 2


async def _open_pr_after_final_approval_with_retry(
    *,
    session: dict,
    project_id: str,
    project: dict,
    mid: str,
    branch: str,
    final_result: dict,
    spec_title: str,
    milestone_ids: list,
) -> tuple[str, str]:
    """Call `_sp._open_pr_after_final_approval` with a bounded retry.

    Layer A of the finalize PR-open ZOMBIE fix (prod spec_1caca65b,
    2026-07-10): the #1 reliability failure was the finalize PR-open
    step failing SILENTLY — the milestone was left complete-with-no-PR
    with no retry and no loud signal, so the spec zombied until a human
    ran `/heal`.

    This wraps the single-shot call with `_PR_OPEN_MAX_RETRIES` extra
    attempts and LOUD structured logging on every attempt. Because the
    underlying open routes through `pr_lifecycle.open_or_update_draft_pr`
    (which calls `_find_open_pr` first), a retry after a transient
    failure that DID open the PR returns the existing PR — never a
    duplicate.

    Returns (pr_url, err) exactly like the wrapped fn: pr_url set on
    success, err carrying the last failure reason otherwise.
    """
    last_err = ""
    for attempt in range(1, _PR_OPEN_MAX_RETRIES + 2):
        try:
            # 2026-10-29: a project step's PR waits while a decision of its
            # project is open (initiatives/gate_guard.py)
            from initiatives.gate_guard import open_pr_gated as _gated  # noqa: PLC0415
            pr_url, err = await _gated(
                _sp._open_pr_after_final_approval,
                session=session, project_id=project_id, project=project,
                mid=mid, branch=branch, final_result=final_result,
                spec_title=spec_title, milestone_ids=milestone_ids,
            )
        except Exception as _open_err:  # noqa: BLE001
            pr_url, err = "", f"open_pr_crashed: {_open_err}"

        if pr_url:
            if attempt > 1:
                _v2_log().info(
                    "pr_open_recovered_on_retry",
                    mid=(mid or "")[:14],
                    branch=branch,
                    attempt=attempt,
                    pr_url=pr_url,
                )
            return pr_url, ""

        last_err = err or "PR open returned no URL"
        _v2_log().warning(
            "pr_open_attempt_failed",
            mid=(mid or "")[:14],
            branch=branch,
            attempt=attempt,
            max_attempts=_PR_OPEN_MAX_RETRIES + 1,
            err=last_err[:300],
        )
        # Empty-repo "no base branch" is deterministic — retrying the same
        # self-PR is pointless. Return immediately so finalize surfaces the
        # actionable notice without burning retries.
        from v2.orchestration.pr_base_guard import (  # noqa: PLC0415
            err_is_no_base as _err_is_no_base,
        )
        if _err_is_no_base(last_err):
            break
        # 2026-10-29: held for an open project decision — retrying in a few
        # seconds can't help; the PR-pending sweep opens it after the answer
        from initiatives.gate_guard import is_held as _is_held  # noqa: PLC0415
        if _is_held(last_err):
            break

    return "", last_err


def _mark_finalize_pr_pending(
    *,
    last_ms: dict,
    reason: str,
    branch: str,
    commit_sha: str,
) -> None:
    """Persist a RECOVERABLE marker when finalize PR-open exhausted its
    retries — the milestone did its work (branch+commit pushed) but the
    PR never opened.

    Layer A of the finalize PR-open ZOMBIE fix. Instead of leaving the
    milestone silently complete-with-no-PR (the old dead-end), we:
      - keep the milestone `complete` (its WORK is genuinely done — the
        branch + commit ARE on GitHub; per the standing rule we NEVER
        auto-fail a spec whose work shipped), and
      - stamp `data.finalize_pr_pending=true` + `data.last_error` so the
        periodic sweep (`recovery_agent._reconcile_pr_open_zombies`) and
        the ops dashboard can SEE it and auto-open the missing PR.

    The sweep already detects this milestone by its structural signature
    (complete + branch + commit + no PR); this marker makes the failure
    OBSERVABLE rather than silent, and future observability can group by
    `finalize_pr_pending`. Best-effort — never raises.
    """
    human_err = f"{_FINALIZE_STAGE_PREFIX.get('pr_open', 'pr_open')}: {reason}"
    last_ms["pr_open_error"] = human_err
    last_ms["pr_open_stage"] = "pr_open"
    last_ms["finalize_pr_pending"] = True
    mid = last_ms.get("milestone_id") or ""
    # Persist the recoverable marker directly on the milestone's `data`
    # JSONB (guarded merge, matches v2.spec.update_milestone_status's
    # `data = data || %s` pattern). Crucially we do NOT touch `status` —
    # the milestone STAYS `complete` because its work genuinely shipped
    # (branch+commit on GitHub). The sweep opens the missing PR; we never
    # auto-fail work that landed.
    if mid:
        try:
            from db import get_cursor as _gc  # noqa: PLC0415
            with _gc() as _cur:
                _cur.execute(
                    """
                    UPDATE milestones
                       SET data = COALESCE(data, '{}'::jsonb) || %s::jsonb,
                           updated_at = NOW()
                     WHERE id = %s
                    """,
                    (
                        __import__("json").dumps(
                            {"finalize_pr_pending": True,
                             "last_error": human_err[:500]},
                        ),
                        mid,
                    ),
                )
        except Exception as _mm_err:  # noqa: BLE001
            _v2_log().error(
                "finalize_pr_pending_persist_failed",
                mid=mid[:14],
                err=str(_mm_err)[:200],
            )
    _v2_log().error(
        "finalize_pr_open_pending_recoverable",
        mid=mid[:14],
        branch=branch,
        commit_sha=(commit_sha or "")[:12],
        reason=reason[:300],
    )


async def _mark_finalize_pr_blocked_no_base(
    *,
    last_ms: dict,
    project: dict,
    project_id: str,
    branch: str,
    commit_sha: str,
    all_ms_results: list,
    wa_send,
    phone: str,
    channel: str,
    chat_id: str,
) -> None:
    """PR-open blocked because the customer's repo has NO base branch distinct
    from the build branch (brand-new/empty repo — see v2.orchestration.pr_base_guard).

    This is NOT the retryable zombie: no amount of retrying opens a PR against a
    self-same base. The WORK shipped (branch+commit are durable on GitHub), so — per
    the standing rule — we NEVER auto-fail it. Instead:
      - keep the milestone `complete`, set `last_ms` honesty flags so the final summary
        renders the real reason (not a clean "✅ Done");
      - stamp a DISTINCT `data.finalize_pr_blocked_no_base` marker (NOT
        `finalize_pr_pending`, so this reads differently from a retryable pending) and
        a `no_base_notice_sent` dedupe bit;
      - SURFACE the bilingual, actionable notice to the customer ONCE.
    The zombie sweep still re-checks this milestone structurally (complete+branch+commit
    +no PR) and, via the shared guard, PARKS it without burning attempts — so once the
    customer adds a base branch the PR opens automatically. Best-effort; never raises."""
    from v2.orchestration.pr_base_guard import (  # noqa: PLC0415
        customer_no_base_notice,
    )
    try:
        repo_full = _sp._project_repo_slug(project)
    except Exception:  # noqa: BLE001
        repo_full = ""
    repo_full = repo_full or project.get("name") or project_id
    mid = last_ms.get("milestone_id") or ""
    human_err = (
        f"{_FINALIZE_STAGE_PREFIX.get('pr_open', 'pr_open')}: repo has no base "
        f"branch distinct from the build branch (empty/new repo) — PR blocked "
        f"pending a customer-created base branch"
    )
    last_ms["pr_open_error"] = human_err
    last_ms["pr_open_stage"] = "pr_open"
    last_ms["finalize_pr_blocked_no_base"] = True
    last_ms.setdefault("branch", branch)
    # Flag every bundled sibling (same project + branch) in-memory so the final
    # summary renders ONE honest no-base line per project — not a phantom
    # "❌ didn't land — send again" per milestone (prod: 3 milestones of the empty
    # Example-Academy/superagent repo each rendered that misleading failure copy).
    for _sib in (all_ms_results or []):
        if _sib is last_ms:
            continue
        if (_sib.get("project_id") or "") != project_id:
            continue
        if (_sib.get("branch") or "") != branch:
            continue
        _sib["finalize_pr_blocked_no_base"] = True
        _sib["pr_open_error"] = human_err
    # Persist the marker (guarded jsonb merge; status STAYS complete — work shipped),
    # then CLAIM the one-time customer send. Dedupe must be a WHERE-guarded claim, NOT
    # a RETURNING read: `UPDATE ... RETURNING` yields the NEW (post-update) row, so a
    # RETURNING of the just-set flag is always 'true' and would suppress EVERY send
    # (fable). We win the send iff the claim UPDATE actually flips the bit (rowcount
    # == 1). Default to sending when we can't dedupe (empty mid / DB error) — a
    # possible rare double-notice is far better than silence; finalize runs once under
    # the finalize lock and the sweep path never sends.
    _send_notice = True
    if mid:
        try:
            from db import get_cursor as _gc  # noqa: PLC0415
            with _gc() as _cur:
                _cur.execute(
                    """
                    UPDATE milestones
                       SET data = COALESCE(data, '{}'::jsonb)
                               || jsonb_build_object(
                                   'finalize_pr_blocked_no_base', true,
                                   'last_error', %s)
                           , updated_at = NOW()
                     WHERE id = %s
                    """,
                    (human_err[:500], mid),
                )
                _cur.execute(
                    """
                    UPDATE milestones
                       SET data = COALESCE(data, '{}'::jsonb)
                               || jsonb_build_object('no_base_notice_sent', true)
                     WHERE id = %s
                       AND COALESCE(data->>'no_base_notice_sent', '') <> 'true'
                    """,
                    (mid,),
                )
                _send_notice = (_cur.rowcount == 1)
        except Exception as _mm_err:  # noqa: BLE001
            _v2_log().error(
                "finalize_pr_blocked_no_base_persist_failed",
                mid=mid[:14], err=str(_mm_err)[:200],
            )
            _send_notice = True  # fail-open to NOTIFY
    _v2_log().warning(
        "finalize_pr_blocked_no_base",
        mid=mid[:14],
        branch=branch,
        commit_sha=(commit_sha or "")[:12],
    )
    if _send_notice:
        try:
            await _safe_send(
                wa_send, phone,
                customer_no_base_notice(repo_full, branch),
                channel, chat_id,
            )
        except Exception as _send_err:  # noqa: BLE001
            _v2_log().error(
                "finalize_pr_blocked_no_base_notice_failed",
                mid=mid[:14], err=str(_send_err)[:200],
            )


async def _mark_finalize_pr_blocked_deploy_scope(
    *,
    last_ms: dict,
    project: dict,
    project_id: str,
    branch: str,
    all_ms_results: list,
    wa_send,
    phone: str,
    channel: str,
    chat_id: str,
) -> None:
    """PR-open found NOTHING to open because the milestone's ENTIRE planned change
    set was CI/CD / GitHub Actions / deploy/infra artifacts that Squad strips
    at commit time (the 2026-09-08 EB-hijack safety boundary). Branch ended 0
    commits ahead of the base → "returned no URL".

    This is NOT a retryable zombie and NOT a crash — it is a permanent WORK
    BOUNDARY: resending is futile (prod spec_3f7eeff5: the customer got the generic
    "didn't land — send again" THREE times). Mirrors _mark_finalize_pr_blocked_no_base:
      - keep the milestone `complete` (NEVER auto-fail; nothing is broken);
      - set in-memory honesty flags on last_ms + every bundled sibling so the rollup
        renders ONE honest out-of-scope line per project — not a phantom "didn't land";
      - persist a DISTINCT marker + a one-time dedupe claim, then SURFACE the bilingual
        out-of-scope notice ONCE.
    All heavy lifting lives in v2.orchestration.deploy_scope_notice. Best-effort;
    never raises."""
    from v2.orchestration.deploy_scope_notice import (  # noqa: PLC0415
        MARKER,
        customer_deploy_scope_notice,
        persist_deploy_scope_marker,
    )
    try:
        repo_full = _sp._project_repo_slug(project)
    except Exception as _slug_err:  # noqa: BLE001
        _v2_log().debug("deploy_scope_repo_slug_failed", err=str(_slug_err)[:120])
        repo_full = ""
    repo_full = repo_full or project.get("name") or project_id
    mid = last_ms.get("milestone_id") or ""
    human_err = (
        f"{_FINALIZE_STAGE_PREFIX.get('pr_open', 'pr_open')}: all planned files were "
        f"CI/CD/deploy/infra artifacts Squad intentionally does not add to a "
        f"customer repo (safety boundary) — nothing to open a PR for; out of scope"
    )
    last_ms["pr_open_error"] = human_err
    last_ms["pr_open_stage"] = "pr_open"
    last_ms[MARKER] = True
    last_ms.setdefault("branch", branch)
    for _sib in (all_ms_results or []):
        if _sib is last_ms:
            continue
        if (_sib.get("project_id") or "") != project_id:
            continue
        if (_sib.get("branch") or "") != branch:
            continue
        _sib[MARKER] = True
        _sib["pr_open_error"] = human_err
    from db import get_cursor as _gc  # noqa: PLC0415
    _send_notice = persist_deploy_scope_marker(
        milestone_id=mid, human_err=human_err, get_cursor=_gc, log=_v2_log,
    )
    _v2_log().warning(
        "finalize_pr_blocked_deploy_scope",
        mid=mid[:14], branch=branch, project_id=project_id[:20],
    )
    if _send_notice:
        try:
            await _safe_send(
                wa_send, phone,
                customer_deploy_scope_notice(repo_full),
                channel, chat_id,
            )
        except Exception as _send_err:  # noqa: BLE001
            _v2_log().error(
                "finalize_pr_blocked_deploy_scope_notice_failed",
                mid=mid[:14], err=str(_send_err)[:200],
            )


def _annotate_finalize_failure(
    *,
    last_ms: dict,
    stage: str,
    reason: str,
    project_id: str,
    branch: str,
) -> None:
    """Surface a finalize-stage failure (preflight/push/pr_open) so the
    customer-facing summary + admin panel + milestones table all see
    the same reason.

    Pre-2026-05-16 finalize set `pr_open_error` on the in-memory
    milestone dict and called `continue`. That broke three places:
    1. `_format_final_summary` renders the milestone via `r.get("error", "failed")`
       and the milestone still had `ok=True, error=""` from the executor →
       customer saw "❌ <project> — failed" with no reason.
    2. The milestones table row stayed at `status='complete'` from
       earlier `roll_up_milestone` writes → admin panel showed green
       milestone with no PR.
    3. `completed_todos` was never re-persisted to session.data, so on
       container recycle the in-memory annotation disappeared.

    This helper centralizes the three writes:
      - in-memory milestone: ok=False, error=<human-readable>, pr_open_error, pr_open_stage
      - milestones table: status='failed', error → data.last_error
      - prints to stdout for grep-from-logs incident triage
    """
    prefix = _FINALIZE_STAGE_PREFIX.get(stage, stage)
    human_err = f"{prefix}: {reason}" if reason else prefix

    last_ms["ok"] = False
    last_ms["error"] = human_err
    last_ms["pr_open_error"] = human_err
    last_ms["pr_open_stage"] = stage

    try:
        _sp.update_milestone_status(
            last_ms.get("milestone_id") or "",
            status="failed",
            error=human_err,
        )
    except Exception as _mu_err:
        print(
            f"[pipeline-v2] finalize-failure: update_milestone_status crashed "
            f"mid={last_ms.get('milestone_id', '')[:14]} stage={stage}: {_mu_err}",
            flush=True,
        )

    print(
        f"[pipeline-v2] finalize-failure stage={stage} project={project_id[:14]} "
        f"branch={branch} reason={reason}",
        flush=True,
    )


def _release_finalize_lock(sid: str, finalize_fp: str) -> None:
    """Clear the finalize lock IFF `finalize_fp` still holds it.

    Safe to call on EVERY exit path — early return, exception, normal
    completion. The `finalize_in_progress = %s` guard makes it a no-op
    when a peer container has already taken the lock over via TTL.

    2026-05-20: this used to live only at the END of the finalize
    body, so the early-return paths (gate-refused on a non-terminal
    milestone, etc.) skipped it and the lock leaked — freezing the
    spec until the 2h TTL (incident: spec_a9ed116b). It now runs in
    the outer function's `finally`, so the lock can never leak.
    """
    if not sid or not finalize_fp:
        return
    try:
        from db import get_cursor as _gc  # noqa: PLC0415
        with _gc() as _cur:
            _cur.execute(
                """
                UPDATE v2_sessions
                   SET data = (data - 'finalize_in_progress'
                                    - 'finalize_started_at')
                 WHERE id = %s
                   AND (data->>'finalize_in_progress') = %s
                """,
                (sid, finalize_fp),
            )
    except Exception as _e:  # noqa: BLE001
        print(
            f"[pipeline-v2] finalize-lock release failed (TTL backstop "
            f"will clean up): {_e}",
            flush=True,
        )


def _persist_milestone_memory(
    *,
    ms: dict,
    pr_url: str,
    session: dict,
    project: dict,
) -> None:
    """Write one workspace_memory row for a completed milestone.

    Direct DB call (no LLM): reads the plan we already stored for
    task_summary/solution, files_changed comes from the milestone. The
    LLM-driven _generate_memory_entry path used by the deprecated
    session_orchestrator is intentionally skipped — adds a Haiku call
    per spec and depends on a `context_summary` field the v2 pipeline
    doesn't populate. If reads later show structured root_cause /
    patterns_learned matter, add a Haiku extractor then.

    Best-effort: caller wraps in try/except so a memory write failure
    can never fail the spec.
    """
    import db
    # Phase 8 (2026-10-29): ms here is the in-memory milestone RESULT dict,
    # which never carries workspace_id — so 125/125 writes in October skipped
    # ("no workspace_id") although the milestone ROW, the session and the
    # project all have it. Resolve it from those instead.
    ws_id = (ms.get("workspace_id") or session.get("workspace_id")
             or (project or {}).get("workspace_id") or "").strip()
    if not ws_id and ms.get("milestone_id"):
        try:
            _row = db.fetch_one("SELECT workspace_id FROM milestones WHERE id = %s",
                                (ms.get("milestone_id"),)) or {}
            ws_id = str(_row.get("workspace_id") or "").strip()
        except Exception as _wse:  # noqa: BLE001
            print(f"[workspace_memory] workspace lookup failed: {type(_wse).__name__}", flush=True)
    if not ws_id:
        print(
            f"[workspace_memory] skip {ms.get('milestone_id','')[:14]} — "
            f"no workspace_id",
            flush=True,
        )
        try:
            from v2 import memory_health as _mh  # noqa: PLC0415
            _mh.record("workspace_memory", "skip", tenant_id=session.get("tenant_id"),
                       session_id=str(session.get("id") or ""), detail={"why": "no_workspace_id"})
        except Exception as _swallowed:  # noqa: BLE001
            _v2_log().debug("best_effort_swallowed", where="spec_pipeline_v2.py:7325", error=type(_swallowed).__name__)
            pass
        return
    plan_text = ms.get("plan") or ""
    plan_obj = _sp._parse_plan_json(plan_text) if plan_text else None
    customer_summary = ""
    if isinstance(plan_obj, dict):
        customer_summary = (plan_obj.get("customer_summary") or "").strip()
    title = (ms.get("title") or "").strip()
    db.save_workspace_memory(
        workspace_id=ws_id,
        tenant_id=(ms.get("tenant_id") or session.get("tenant_id") or ""),
        project_id=(ms.get("project_id") or ""),
        project_name=(project.get("name") or ms.get("project_id") or ""),
        session_id=str(session.get("id") or ""),
        task_summary=title[:500],
        root_cause="",
        solution=(customer_summary or title)[:2000],
        files_changed=(ms.get("files_changed") or []),
        patterns_learned=[],
        pr_url=pr_url,
    )
    db.prune_workspace_memory(ws_id, keep=50)
    try:
        from v2 import memory_health as _mh  # noqa: PLC0415
        _mh.record("workspace_memory", "write", tenant_id=(ms.get("tenant_id") or session.get("tenant_id")),
                   session_id=str(session.get("id") or ""), n=len(ms.get("files_changed") or []))
    except Exception as _swallowed:  # noqa: BLE001
        _v2_log().debug("best_effort_swallowed", where="spec_pipeline_v2.py:7352", error=type(_swallowed).__name__)
        pass
    print(
        f"[workspace_memory] saved {ms.get('milestone_id','')[:14]} "
        f"ws={ws_id[:12]} pr={pr_url}",
        flush=True,
    )


async def _finalize_per_todo_pipeline_v2(
    *,
    session: dict,
    wa_send: Callable,
) -> None:
    """Group completed milestones by project and emit one PR summary
    line per project. Uses the legacy `_format_final_summary` shape so
    the customer-visible final message is consistent.

    When SQ_PREVIEW_GATE_BEFORE_PR is on, we open the PR per project
    HERE (after the customer's final ✅) instead of inside the
    executor. Per-PR billing fires per `feedback_billing_per_pr.md` —
    one billing event per project, even on a single multi-project spec.

    ── 2026-05-16 incident fix (spec_946ce13ae65c4b84) ──
    Hard guard at entry: refuse to render the "Spec finished" summary
    unless EVERY milestone in this spec is actually terminal. Customer
    transcript at 1:12 PM showed "Task complete — 1 PR(s) opened
    covering 6 milestone(s)" + 5 bare ❌ + "Spec finished" emitted
    after todo idx 0 even though 9 more todos were still in
    `status='planning'`. Multiple paths can call finalize (auto-flow
    on success, exhausted-retries fallback, legacy `_execute_and_rollup`
    parking-guard miss, recovery agent races); rather than try to
    audit every one, gate finalize itself on DB ground truth.
    """
    from job_queue import durable_hooks as _dqh  # noqa: PLC0415
    if _dqh.route_finalize(session):
        return  # week-3 phase 2: enqueued — the worker runs finalize (push/PR)
    sid = session["id"]
    phone = session["phone"]
    channel = session.get("channel", "web") or "web"
    chat_id = session.get("chat_id", phone) or phone

    # Per-todo messages: every todo whose result is recorded shows its
    # terminal emoji before the final result message (safety net for exits
    # that did not mark it — cascade-abort, budget stop, …).
    try:
        _v2_tm = _v2_data_from_session(session) or {}
        await _tm.close_out(
            session, _v2_tm.get("spec_id") or (session.get("data") or {}).get("spec_id") or "",
            _v2_tm.get("todo_ids") or [], _v2_tm.get("completed_todos") or [],
            total=int(_v2_tm.get("total", 0) or 0), flush_all=True)   # no post left waiting
    except Exception as _tm_err:  # noqa: BLE001
        print(f"[todo-msg] finalize close-out failed: {_tm_err}", flush=True)

    # ── Finalize-lock (2026-05-18 founder incident) ─────────────────
    # Two leader-elected recovery paths can still race-finalize the
    # same session: _recover_from_restart at container boot + the
    # periodic _sweep_orphan_mid_retry_stalls. Plus the normal
    # last-todo-done path in `_after_todo_pipeline_result_v2`. Without
    # serialization, the first call's per-project preflight + push +
    # cleanup_workspace tears down the persistent workspace, and the
    # next call's preflight sees "no .git" and emits "Build failed
    # before push" — overwriting customer-visible success with
    # failure. Atomic JSONB merge here serializes them: only one
    # container at a time can be inside finalize for this session.
    #
    # ── 2026-05-18 (Phase C: C3) ──
    # Stale TTL raised from 30 min to 2 hours. Pre-fix: multi-project
    # finalize on a heavy monorepo (10 projects × preflight + push +
    # PR-open) legitimately ran ~35-40 min; at the 30-min mark a peer
    # container's recovery sweep saw the lock as stale and stole it,
    # leading to the workspace-nuke race the lock was supposed to
    # prevent. `finalize_started_at` is also bumped within
    # `_bump_heartbeats` so the live holder's lock stays fresh for
    # legitimate work; the 2h TTL is just the safety net for the
    # case where the holder actually died.
    import uuid
    from datetime import datetime as _datetime
    from datetime import timezone as _tz

    # Phase C: C3 — embed CONTAINER_FINGERPRINT in the lock fp so the
    # heartbeat task (which only knows the container fp) can
    # selectively bump THIS container's finalize lock without touching
    # locks held by peer containers.
    from v2.heartbeat import CONTAINER_FINGERPRINT as _CFP  # noqa: PLC0415
    _finalize_fp = f"fl_{_CFP}_{uuid.uuid4().hex[:14]}"
    _finalize_started_iso = _datetime.now(_tz.utc).isoformat()
    try:
        from db import get_cursor as _gc_fl  # noqa: PLC0415
        with _gc_fl() as _cur_fl:
            _cur_fl.execute(
                """
                UPDATE v2_sessions
                   SET data = COALESCE(data, '{}'::jsonb) || %s::jsonb
                 WHERE id = %s
                   AND (
                         (data->>'finalize_in_progress') IS NULL
                      OR (data->>'finalize_in_progress') = ''
                      OR (data->>'finalize_started_at')::timestamptz
                           < NOW() - make_interval(secs => %s)
                       )
                RETURNING data->>'finalize_in_progress' AS holder
                """,
                (
                    json.dumps({
                        "finalize_in_progress": _finalize_fp,
                        "finalize_started_at":  _finalize_started_iso,
                    }),
                    sid,
                    _flock.stale_s(),
                ),
            )
            _row_fl = _cur_fl.fetchone()
            if not _row_fl or _row_fl.get("holder") != _finalize_fp:
                print(f"[pipeline-v2] finalize lock held by another caller for sid={sid[:12]} — "
                      "bailing (this would have raced + nuked the workspace pool)", flush=True)
                _flock.retry_after_bail(session, sid)  # a dead holder's lock: come back once stale
                return
    except Exception as _fl_err:
        # DB error → proceed without the lock. Pre-existing behavior
        # (less safe than locking but never worse than crashing here).
        print(
            f"[pipeline-v2] finalize-lock acquire failed (proceeding "
            f"unguarded): {_fl_err}",
            flush=True,
        )

    # ── 2026-05-19 finalize-lock heartbeat fix ──
    # Register THIS coroutine's lock fp with the heartbeat task so it
    # bumps `finalize_started_at` while we're alive. If we die (crash,
    # cancellation), the unregister in `finally` ensures the heartbeat
    # stops bumping → the DB lock ages past the 2h TTL → the next
    # finalize call can claim it. Previously every fp matching this
    # container's prefix got bumped, including abandoned ones.
    from v2.heartbeat import (
        register_active_finalize_fp as _hb_reg,
    )
    from v2.heartbeat import (
        unregister_active_finalize_fp as _hb_unreg,
    )
    _hb_reg(_finalize_fp)
    try:
        await _finalize_per_todo_pipeline_v2_body(
            session=session, wa_send=wa_send,
            _finalize_fp=_finalize_fp, sid=sid,
        )
    finally:
        _hb_unreg(_finalize_fp)
        # Release the finalize lock on EVERY exit path — early return
        # (gate-refused / push fail), exception, or normal completion.
        # Before this, release lived at the end of the body and the
        # early returns skipped it, freezing the spec for 2h.
        _release_finalize_lock(sid, _finalize_fp)
    return


def _detect_no_op_milestones(spec_id: str) -> list[dict]:
    """Milestones that completed (terminal-ok) WITHOUT changing code — the
    'NO_CHANGES_NEEDED' no-op that slips through EVERY diff-based gate
    (contract/build/test all have nothing to check when there's no diff).
    The agent can wrongly declare a real bug "already correct" and report
    success with zero edits. Returns [{milestone_id, todo_id, project_id,
    reason}] so the reviewer can catch the fake success."""
    if not spec_id:
        return []
    out: list[dict] = []
    try:
        from db import get_cursor as _gc_noop  # noqa: PLC0415
        with _gc_noop() as _cur_noop:
            _cur_noop.execute(
                """
                SELECT m.id, m.todo_id, m.project_id, m.status,
                       m.commit_sha, m.data
                  FROM milestones m
                  JOIN todos t ON t.id = m.todo_id
                 WHERE t.spec_id = %s
                """,
                (spec_id,),
            )
            _rows_noop = _cur_noop.fetchall() or []
    except Exception:
        return []
    for r in _rows_noop:
        data = r.get("data")
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except Exception:
                data = {}
        data = data if isinstance(data, dict) else {}
        no_diff = bool(data.get("no_diff"))
        status = (r.get("status") or "").lower()
        is_terminal_ok = status in ("complete", "completed")
        # no-op = explicit no_diff flag OR a "done" milestone with no commit.
        if no_diff or (is_terminal_ok and not (r.get("commit_sha") or "").strip()):
            out.append({
                "milestone_id": r.get("id", ""),
                "todo_id": r.get("todo_id", ""),
                "project_id": r.get("project_id", ""),
                "reason": (data.get("no_diff_reason") or "")[:300],
            })
    return out


def _build_round_verdict(
    spec: dict, all_ms_results: list[dict], no_ops: list[dict] | None = None,
) -> dict:
    """Lightweight, reviewer-facing summary for the pre-PR build-round
    gate: how many contracts will be verified + the diff footprint + any
    NO-CHANGE (no-op) todos. Cheap — NO build runs here; the reviewer is
    deciding WHETHER to run it."""
    contracts = spec.get("contracts") or []
    if isinstance(contracts, str):
        try:
            contracts = json.loads(contracts)
        except Exception:
            contracts = []
    projects: dict[str, int] = {}
    for ms in all_ms_results or []:
        pid = ms.get("project_id") or ""
        fc = ms.get("files_changed") or []
        projects[pid] = projects.get(pid, 0) + (len(fc) if isinstance(fc, list) else 0)
    n_contracts = len(contracts) if isinstance(contracts, list) else 0
    n_projects = len([p for p in projects if p])
    n_files = sum(projects.values())
    no_ops = no_ops or []
    summary = (
        f"{n_contracts} contract(s) to verify · {n_projects} project(s) · "
        f"{n_files} file(s) changed"
    )
    if no_ops:
        summary += f" · ⚠️ {len(no_ops)} NO-CHANGE todo(s)"
    return {
        "contracts_total": n_contracts,
        "projects": n_projects,
        "files_changed": n_files,
        "no_ops": no_ops,
        "no_op_count": len(no_ops),
        "summary": summary,
    }


async def _maybe_open_build_round_gate(
    *, session: dict, all_ms_results: list[dict], spec_id: str,
    wa_send: Callable, phone: str, channel: str, chat_id: str,
) -> str | None:
    """Pre-PR 'build round' review gate (founder design 2026-06-26),
    OPT-IN per tenant via flag `build_round_requires_approval` == "on".

    When finished work reaches finalize, ask the tenant super-admins
    whether to run the build round (preflight + contract verification) or
    skip straight to the PR. Reuses the approval_gate plumbing (persist +
    notify + park awaiting_approval; resume via spec_pipeline_resumer's
    finalize_build branch, which re-enters finalize).

    Returns:
      None         — flag off, no tenant, or no approver reachable → behave
                     exactly as today (ungated): caller keeps is_preflight_enabled.
      "build"      — reviewer approved → force the build round ON.
      "skip"       — reviewer declined the build → skip it, open the PR.
      "__parked__" — gate open / still pending → caller MUST return now
                     (do NOT open PRs); resume re-enters finalize later.
    """
    tenant_id = (session.get("tenant_id") or "")
    if not tenant_id:
        return None
    # OFF by default. Two independent arming flags:
    #   build_round_requires_approval=on → review EVERY spec before PR.
    #   noop_review_required=on          → review ONLY specs that contain a
    #                                      NO-CHANGE (no-op) todo, the
    #                                      "fake success" shape. Lighter
    #                                      touch: doesn't gate normal specs.
    try:
        from flags import service as _flags  # noqa: PLC0415
        _armed = (_flags.get(
            "build_round_requires_approval", tenant_id=tenant_id, default="",
        ) or "") == "on"
        _noop_armed = (_flags.get(
            "noop_review_required", tenant_id=tenant_id, default="",
        ) or "") == "on"
    except Exception:
        return None
    if not _armed and not _noop_armed:
        return None

    # Read the FRESH approval_request from DB — the in-memory session can
    # be stale across the park → reply → resume hop.
    _ar = None
    try:
        from db import get_cursor as _gc_brg  # noqa: PLC0415
        with _gc_brg() as _cur_brg:
            _cur_brg.execute(
                "SELECT approval_request FROM v2_sessions WHERE id=%s",
                (session.get("id", ""),),
            )
            _row_brg = _cur_brg.fetchone()
        _ar = (_row_brg or {}).get("approval_request") if _row_brg else None
    except Exception:
        _ar = None

    if isinstance(_ar, dict) and _ar.get("gate_kind") == "finalize_build":
        _st = (_ar.get("status") or "").lower()
        if _st == "approved":
            return "build"
        if _st == "denied":
            return "skip"
        # pending → still waiting on the reviewer; don't re-open, don't PR.
        return "__parked__"

    # No finalize gate yet → detect no-ops + build a verdict + open one.
    no_ops = _detect_no_op_milestones(spec_id)
    # noop-only mode (build_round off): gate ONLY when a suspicious no-op
    # is actually present; otherwise behave exactly as ungated.
    if not _armed and _noop_armed and not no_ops:
        return None
    try:
        from v2.spec import get_spec as _get_spec_brg  # noqa: PLC0415
        spec = _get_spec_brg(spec_id) or {"id": spec_id}
    except Exception:
        spec = {"id": spec_id}
    verdict = _build_round_verdict(spec, all_ms_results, no_ops=no_ops)

    # Representative anchors for ref_code / audit (the finalize_build
    # resume path ignores todo_idx).
    _first = (all_ms_results or [{}])[0] if all_ms_results else {}
    _todo = {"id": _first.get("todo_id", ""), "description": spec.get("user_message", "")}
    _ms = {
        "id": _first.get("milestone_id", ""),
        "project_id": _first.get("project_id", ""),
        "tenant_id": tenant_id,
    }
    _project = {"id": _first.get("project_id", ""), "tenant_id": tenant_id}

    try:
        from v2.approval_channels import send_to_approver  # noqa: PLC0415
        from v2.approval_gate import (  # noqa: PLC0415
            build_finalize_review_request,
            open_gate,
        )
    except Exception as _imp_err:
        print(
            f"[pipeline-v2] build-round gate import failed (proceeding "
            f"ungated): {_imp_err}",
            flush=True,
        )
        return None

    _req = build_finalize_review_request(
        session=session, spec=spec, todo=_todo, milestone=_ms,
        project=_project, verdict=verdict,
    )

    async def _send_customer(msg: str) -> None:
        await _safe_send(wa_send, phone, msg, channel, chat_id)

    try:
        _ok = await open_gate(
            request=_req, session=session,
            send_to_approver=send_to_approver, send_to_customer=_send_customer,
        )
    except Exception as _open_err:
        print(
            f"[pipeline-v2] build-round gate open failed (proceeding "
            f"ungated): {_open_err}",
            flush=True,
        )
        return None
    if not _ok:
        # No reachable approver → don't block the spec; proceed normally.
        return None
    print(
        f"[pipeline-v2] build-round gate OPENED spec={spec_id[:14]} "
        f"req={_req.request_id} verdict={verdict['summary']!r}",
        flush=True,
    )
    return "__parked__"


def _repair_restore_status(cur_status: str, prior_status: str) -> Optional[str]:
    """The terminal status a finalize-repair re-run must restore its milestone to
    (or None = leave it). A diff-harvest repair (`_xspec_reexecute_todo`) must:
      - never leave the milestone `executing` (the zombie the #403 sweep nets), and
      - never DEMOTE an already-shipped `complete` milestone to `failed` (a repair
        crash/drain flips it via the executor's failure guard; the #403 sweep only
        touches NON-terminal rows, so this wrong-terminal would stick — fable
        2026-08-16). Contract drift is carried by the RED check, not by milestone
        status; a shipped milestone stays `complete`.
    Genuine terminals from a fresh run (a prior-`failed`/`cancelled`/`skipped`
    milestone) are preserved verbatim."""
    if cur_status == "executing":
        return prior_status if prior_status != "executing" else "complete"
    if cur_status == "failed" and prior_status == "complete":
        return "complete"
    return None


async def _xspec_reexecute_todo(
    *, session: dict, wa_send: Callable, ms: dict,
    directive: str, total: int, all_projects: dict, escalate: int = 0,
) -> dict:
    """Re-run ONE milestone's executor with a hard conform `directive` (STEP C
    internal repair). Reuses the existing serial-chain executor
    (`_sp._run_one_serial_todo`) with the directive threaded in as `feedback` —
    NOT a re-entry of the full analyze→plan→preview kickoff. The executor commits
    on top of the todo's existing branch. Returns the fresh per-file diff for
    this todo (`{filepath: diff}`) or {} on any failure. Never raises.

    `escalate` (0-based) bumps `_retry_priority_var` so each successive repair
    pass for the SAME drifted party runs on a stronger rung of the model chain
    — "spend more to converge" toward full contract compliance. Same mechanism
    as the graft-repair loop; guaranteed reset so it never leaks to later calls.
    """
    _mid = ms.get("milestone_id") or ms.get("id") or ""
    _prior_status = "complete"
    try:
        _pid = ms.get("project_id", "") or ""
        _idx = _toi(ms.get("todo_id") or "")   # the DURABLE order_idx (2026-09-06); a DB milestone row has no todo_idx
        if _idx is None:
            _idx = int(ms.get("todo_idx") or 0)
        _branch = ms.get("branch", "") or ""
        _refreshed = _sp.get_milestone(_mid) or ms
        _prior_status = (_refreshed.get("status") or "complete")
        _esc_tok = None
        if escalate and escalate > 0:
            try:
                from claude_runner import _retry_priority_var as _rpv  # noqa: PLC0415
                _esc_tok = _rpv.set(int(escalate))
            except Exception:  # noqa: BLE001
                _esc_tok = None
        try:
            exec_result = await _sp._run_one_serial_todo(
                session=session,
                project_id=_pid,
                mid=_mid,
                ms=_refreshed,
                idx=_idx,
                total=int(total or (_idx + 1)),
                prev_branch=_branch,
                is_last=False,          # never open a PR from a repair re-run
                feedback=directive,     # the hard conform directive → executor prompt
                wa_send=wa_send,
            )
        finally:
            if _esc_tok is not None:
                try:
                    from claude_runner import _retry_priority_var as _rpv  # noqa: PLC0415
                    _rpv.reset(_esc_tok)
                except Exception:  # noqa: BLE001
                    pass
        if exec_result.get("ok") is False:   # a failed repair never ships its commit (audit D8)
            _cr.reset_failed_repair_workspace(
                spec_id=_resolve_spec_id_for_pool(session) or "", project_id=_pid,
                sha=(ms.get("commit_sha") or _refreshed.get("commit_sha") or "").strip(),
                ws_pool=_ws_pool)
            return {}
        return exec_result.get("diff_per_file") or {}
    except Exception as _e:  # noqa: BLE001
        _v2_log().warning(
            "xspec repair: re-execute of milestone %s failed (non-fatal): %s",
            (ms.get("milestone_id") or "?")[:12], _e)
        return {}
    finally:
        # ZOMBIE ROOT FIX (2026-08-16): this re-runs an ALREADY-terminal milestone
        # and grabs only its diff — it does NOT go through the pipeline's post-todo
        # terminalization. `_run_one_serial_todo` flips the milestone to
        # 'executing', so without this it stays 'executing' forever under a spec
        # that finalize then marks completed_unverified (spec_7bea372df8 /
        # af6986df). Restore the terminal status here so no zombie is CREATED
        # (the recovery sweep is the net; this removes the source). REPAIR>BLOCK:
        # the milestone already shipped — contract drift is tracked by the RED
        # required-check, not by leaving the milestone non-terminal.
        try:
            if _mid:
                _post = _sp.get_milestone(_mid) or {}
                _restore_to = _repair_restore_status(_post.get("status") or "",
                                                     _prior_status)
                if _restore_to:
                    from v2.spec import update_milestone_status as _ums_restore
                    _ums_restore(_mid, status=_restore_to)
                    _v2_log().info("xspec repair: restored milestone %s → %s",
                                   _mid[:12], _restore_to)
        except Exception as _re:  # noqa: BLE001
            _v2_log().warning("xspec repair: status restore failed for %s: %s",
                              (_mid or "?")[:12], _re)


def _finalize_full_files(session, spec_id: str, todo_diffs: dict, party_index: dict, contracts=None) -> dict:
    """Each party's CURRENT files (+ imported Python modules as @ctx/) from its
    workspace — the finalize gate (routes/prefixes outside
    the hunk, P2 shape checks) and the STEP-C treaty verify read the SAME set.
    Best-effort; {} on any failure (never blocks, I1)."""
    try:
        _pool_sid = _resolve_spec_id_for_pool(session) or spec_id or ""
        if not _pool_sid:
            return {}
        from v2.contracts.full_files import read_party_full_files  # noqa: PLC0415
        full = read_party_full_files(todo_diffs, party_index, contracts=contracts, workspace_for=
                                     lambda _p: _ws_pool.workspace_path(_pool_sid, _p))
        if full:
            _v2_log().info("contract full-file grounding: read %s file(s) across %s party(ies) for %s",
                           sum(len(v) for v in full.values()), len(full), (spec_id or "?")[:14])
        return full or {}
    except Exception as _ff_err:  # noqa: BLE001
        _v2_log().warning("contract full-file read skipped: %s", str(_ff_err)[:160])
        return {}


def _xspec_party_index(milestones_per_project: dict) -> dict:
    """party_key (todo_id AND idx:<n>) → milestone dict, so an enforce-repair
    drift row (keyed by the contract party) can find the milestone to re-run."""
    index: dict = {}
    for _ms_list in (milestones_per_project or {}).values():
        for _ms in (_ms_list or []):
            _tidx = _ms.get("todo_idx")
            if _tidx is None:
                continue
            _tidx = int(_tidx)
            _tid = _ms.get("todo_id") or ""
            if _tid:
                index[_tid] = _ms
            index[f"idx:{_tidx}"] = _ms
    return index


async def _publish_contract_statuses(
    *, milestones_per_project, all_projects, enforce_result,
    audit_catches, spec_id: str, finalize_diverged: bool = False,
    session=None, finalize_reason: str = "",
) -> None:
    """Finalize wiring for the contract-compliance GitHub status ("حط احمر").
    Builds one target per delivered commit, resolves each project's repo+token
    via the pipeline's own resolver, and posts RED/GREEN. `finalize_diverged`
    forwards the diff-vs-diff finalize gate's detection so a divergence STEP C's
    treaty verifier missed still posts RED (2026-07-22). Best-effort (I1)."""
    try:
        from v2.contracts.contract_status import (  # noqa: PLC0415
            build_pr_targets,
            publish_spec_contract_statuses,
        )

        async def _rt(pid):
            return await _resolve_repo_full_and_token(
                (all_projects or {}).get(pid) or {}, pid)

        _targets = build_pr_targets(milestones_per_project)
        await publish_spec_contract_statuses(
            pr_targets=_targets,
            enforce_result=enforce_result, audit_catches=audit_catches,
            resolve_repo_token=_rt, finalize_diverged=finalize_diverged,
            finalize_reason=finalize_reason, spec_id=spec_id, pre_pr=True,  # PR-head re-post = the one check
            log=lambda m: _v2_log().info("contract-status %s: %s",
                                         (spec_id or "?")[:14], m),
        )
    except Exception as _e:  # noqa: BLE001
        _v2_log().warning(
            "contract-status publish failed (non-fatal) for %s: %s",
            (spec_id or "?")[:14], _e)


async def _run_xspec_enforce_repair(
    *, session: dict, wa_send: Callable, contracts, todo_diffs,
    todo_projects, milestones_per_project, all_projects, spec_id: str, ct_result=None,
) -> dict:
    """Finalize wiring for STEP C. Builds the party→milestone index, threads a
    `re_execute` closure onto the reusable serial executor, runs the bounded
    enforce-repair orchestrator, and surfaces the honest note when the repair
    budget is exhausted. Best-effort; never raises, never blocks (I1)."""
    empty = {"attempted": 0, "repaired": [], "resolved": True,
             "residual": [], "honest_note": ""}
    # ── PENDING-FIRST (risk #7) ── mark the contract check pending on every
    # PR head BEFORE the crash-prone repair runs. If this worker dies mid-
    # verify, the pending status persists → the PR shows the check as still
    # verifying; a missing status would read as "nothing to check".
    try:
        from v2.contracts.contract_status import (  # noqa: PLC0415
            build_pr_targets as _bpt,
        )
        from v2.contracts.contract_status import (
            publish_pending_statuses as _pending,
        )

        async def _rt_p(pid):
            return await _resolve_repo_full_and_token(
                (all_projects or {}).get(pid) or {}, pid)
        await _pending(pr_targets=_bpt(milestones_per_project),
                       resolve_repo_token=_rt_p,
                       log=lambda m: _v2_log().info("contract-status %s: %s",
                                                    (spec_id or "?")[:14], m))
    except Exception as _pend_err:  # noqa: BLE001
        _v2_log().warning("contract-status pending post failed (non-fatal): %s",
                          _pend_err)
    try:
        from v2.contracts.contract_registry import (  # noqa: PLC0415
            run_finalize_enforce_repair as _enforce,
        )
        _party_index = _xspec_party_index(milestones_per_project)
        _total = len({k for k in _party_index if k.startswith("idx:")}) or 1
        # Per-party escalation ledger: each re-run of the SAME drifted party
        # climbs one rung of the model chain (0-based). Tracked in the closure
        # so the callback signature stays unchanged (test-compatible).
        _party_attempts: dict = {}

        async def _re_execute(*, party_key, directive, contracts,
                              todo_diffs, todo_projects):
            _ms = _party_index.get(party_key)
            if _ms is None:
                return None
            _lvl = _party_attempts.get(party_key, 0)
            _party_attempts[party_key] = _lvl + 1
            _fresh = await _xspec_reexecute_todo(
                session=session, wa_send=wa_send, ms=_ms,
                directive=directive, total=_total, all_projects=all_projects,
                escalate=_lvl)
            if not _fresh:
                return None
            # Re-stamp the fresh diff under BOTH keys so re-verify sees it.
            _updated = dict(todo_diffs or {})
            _tidx = _ms.get("todo_idx")
            _tid = _ms.get("todo_id") or ""
            for _k in ([_tid] if _tid else []) + (
                    [int(_tidx)] if _tidx is not None else []):
                _merged = dict(_updated.get(_k) or {})
                _merged.update(_fresh)
                _updated[_k] = _merged
            return _updated

        _tenant = (session.get("tenant_id") or "") \
            if isinstance(session, dict) else ""
        _ws = (session.get("workspace_id") or "") if isinstance(session, dict) else ""
        # Full current file content per party (read from the workspace) so the
        # treaty verifier can resolve a C# class-level `[Route]` prefix that sits
        # OUTSIDE the changed hunk — the #1 FALSE-`unverifiable` drift that forced
        # a needless repair/"revising" loop (0 wrong_endpoint, 100% unverifiable/
        # no_facts in prod). Best-effort; never blocks (I1).
        _party_full = _finalize_full_files(session, spec_id, todo_diffs, _party_index, contracts)
        _p2 = _p2r.step_c_rechecker(ct_result, None, session=session, spec_id=spec_id, contracts=contracts, todo_projects=todo_projects, all_projects=all_projects, full_files_for=lambda _d: _finalize_full_files(session, spec_id, _d, _party_index, contracts))  # F4
        _res = await _enforce(
            tenant_id=_tenant, contracts=contracts, todo_diffs=todo_diffs,
            todo_projects=todo_projects, re_execute=_re_execute,
            max_attempts=2, spec_id=spec_id, workspace_id=_ws,
            party_full_files=(_party_full or None), p2=_p2)
        _res = _p2r.recheck_unproven(_res, None, contracts=contracts, todo_diffs=_res.get("diffs") or todo_diffs, todo_projects=todo_projects, tenant_id=_tenant, workspace_id=_ws, party_full_files=(_party_full or None))  # F5
        # I1: honest note only, NEVER a customer-facing contract rejection (explain on → step note + summary).
        if not _res.get("resolved") and _res.get("honest_note") and False:
            phone = session.get("phone", "") if isinstance(session, dict) else ""
            channel = (session.get("channel") or "web") \
                if isinstance(session, dict) else "web"
            chat_id = (session.get("chat_id") or phone) \
                if isinstance(session, dict) else phone
            await _safe_send(wa_send, phone, _res["honest_note"], channel, chat_id)
        return _res
    except Exception as _e:  # noqa: BLE001
        _v2_log().warning("xspec enforce-repair wiring failed for %s: %s — FAIL CLOSED",
                          (spec_id or "?")[:14], _e)
        return _cr.enforce_crashed_result(empty, _e)


def _acceptance_trace_is_unbuilt(acceptance_coverage, acceptance_criteria) -> bool:
    """True when the spec-gen acceptance→todo traceability map was never BUILT.

    Signature of the defect (prod, 2026-10-05, founder's own workspace —
    spec_3028e4a2 / spec_4d0444d3 / spec_701b28bb): all todos completed + a real
    PR shipped, yet finalize stamped `partial_success`. Root — when the generator
    emits legacy STRING-shape acceptance criteria, the spec-gen hardener
    fabricates `covered_by_todo_titles: []` for EVERY criterion
    (`spec_generator.py`); `coverage_honesty.classify` then reads each empty cover
    as NOT_PLANNED and the honest-completion gate hard-fails the spec (→ #583
    promotion → false partial_success). An all-empty map is a TOOLING gap, not a
    plan-time gap.

    Deliberately NARROW / fail-safe — returns True ONLY for that exact signature:
    `acceptance_coverage` is a NON-EMPTY list carrying at least one dict entry, and
    NOT ONE entry resolves a covering todo title. Everything else → False:
      • no acceptance criteria                        → False
      • map is None / [] / not a list (stale read)    → False (classify maps
        no-trace-data to UNVERIFIED, which never blocks — nothing to suppress)
      • ANY single criterion is mapped                → False (a genuine partial
        gap — some mapped, one not — must keep blocking)
    Pure; never raises."""
    crits = [c for c in (acceptance_criteria or [])
             if isinstance(c, str) and c.strip()]
    if not crits:
        return False
    if not isinstance(acceptance_coverage, list) or not acceptance_coverage:
        return False
    dict_entries = [e for e in acceptance_coverage if isinstance(e, dict)]
    if not dict_entries:
        return False
    any_mapped = any(
        any(isinstance(t, str) and t.strip()
            for t in (e.get("covered_by_todo_titles") or []))
        for e in dict_entries
    )
    return not any_mapped


def _should_suppress_honest_block(hc, trace_unbuilt: bool) -> bool:
    """Finalize WIRING decision: should the honest-completion gate's block be
    SUPPRESSED (the spec left as a clean `completed`) instead of flipping the
    terminal state? True iff the block is driven ONLY by `unaddressed` criteria
    (Piece 1), carries NO `stub_blockers` (Piece 2 is diff-grounded — never
    suppressed), and the acceptance traceability was never built
    (`trace_unbuilt`). This does NOT redefine the gate; it only refuses to let an
    UNBUILT-TRACE false positive flip an otherwise-clean all-completed/≥1-PR spec.
    Pure; never raises."""
    if not isinstance(hc, dict) or not trace_unbuilt:
        return False
    if not hc.get("unaddressed"):
        return False
    if hc.get("stub_blockers"):
        return False
    return True


def honest_failed_state_from_rollup(
    counter_state: str, rolled_up_state: str, durable_pr_count: int = 0,
) -> str:
    """Reconcile finalize's PR-count terminal state against milestone truth.

    The finalize classifier derives the spec's terminal state from PR/failure
    COUNTERS (`_n_pr==0 → failed`), which fires BEFORE the `_n_fail>0 →
    partial_success` branch. So a spec that opened zero PRs but has a MIX of a
    genuinely-completed milestone (e.g. a legit no-change / idempotent todo) and
    a failed one is stamped `failed` — burying real completed work in the
    `failed` bucket, telling the customer nothing worked, and polluting the
    self-backlog ledger. The reconciler run immediately after (which rewrites the
    todo ROWS to their milestone-derived truth) then leaves the persisted SPEC
    state disagreeing with its own todos — the invariant violation the reconciler
    docstring itself flags.

    This trusts the reconciled todo rollup ONLY to promote OUT of `failed`, and
    ONLY to `partial_success` (which `roll_up_spec_state` returns only when ≥1
    todo has a truly-complete milestone AND ≥1 todo failed — i.e. real completed
    work provably exists). It never touches any other terminal state, never
    promotes to a clean `completed` (0-PR clean success is a lie — spec_946ce13),
    and never invents success the todos don't show. Pure.

    Second blind spot (2026-10-05, prod spec_084f932 — founder's own workspace):
    a spec whose todos ALL completed (so `roll_up_spec_state` returns
    `"completed"`, NOT `"partial_success"`) with REAL PRs on their milestone rows
    was still stamped `failed` — the PR COUNTER `_n_pr` under-read to 0 from
    stale/cross-host `all_ms_results` while the DB held the PRs. The first
    promotion only fires on a `partial_success` rollup, so this all-completed
    shape fell through and the customer's two shipped PRs were buried under
    `failed`. When the rollup says every todo completed AND ≥1 PR is DURABLY
    recorded in the DB (`durable_pr_count`, counted by the caller from the spec +
    milestone rows — proven, never invented), promote `failed` → `partial_success`
    too. Still never a clean `completed` (keeps the 0-PR invariant, spec_946ce13),
    still gated on provable shipped work — only the already-failed, provably-shipped
    case is rescued.
    """
    if counter_state != "failed":
        return counter_state
    if rolled_up_state == "partial_success":
        return rolled_up_state
    if rolled_up_state == "completed" and durable_pr_count >= 1:
        return "partial_success"
    return counter_state


def honest_no_changes_state_from_rollup(
    counter_state: str, rolled_up_state: str, durable_pr_count: int = 0,
) -> str:
    """Sibling of `honest_failed_state_from_rollup` for the `no_changes_needed` arm.

    Finalize stamps `no_changes_needed` when the counters read
    `_n_pr==0 and _n_fail==0 and _all_clean` — every milestone read ok but nothing
    shipped, so the request looked ALREADY satisfied and the customer is told "what
    you asked for is already in place, no code changes were needed." The SAME
    stale/cross-host `all_ms_results` under-read that buried the `failed` arm's PRs
    (prod spec_084f932 / spec_760e1bd0 — durable PRs on every milestone row, yet
    `_n_pr` read 0) can ALSO drop every milestone `pr_url` while the rows still read
    ok — landing a durably-shipped spec in THIS arm instead of `failed`, so the
    "already in place" line is a lie and the terminal state is wrong (the residual
    hole flagged in #584: the durable-PR reconciliation was gated to the `failed`
    arm only).

    When the DB proves ≥1 PR durably shipped AND the reconciled milestone rollup
    shows real completed work, this is NOT a no-op: promote
    `no_changes_needed` → `partial_success`. Mirrors the sibling's conservatism —
    NEVER a clean `completed` (the under-read that hid the PR can hide a failure
    too; the 0-surfaced-PR clean-success invariant, spec_946ce13). A genuine no-op
    has no durable PR on the spec/milestone rows → `collect_durable_prs` returns
    `{}` → `durable_pr_count==0` → returns `no_changes_needed` unchanged. Pure;
    never raises on well-formed input.
    """
    if counter_state != "no_changes_needed":
        return counter_state
    if durable_pr_count >= 1 and rolled_up_state in ("completed", "partial_success"):
        return "partial_success"
    return counter_state


def undelivered_pr_notice(
    surfaced_pr_count: int, durable_pr_urls: list,
) -> Optional[str]:
    """Corrective customer message when the final summary under-reported a PR.

    `honest_failed_state_from_rollup` (+ the durable re-read at the finalize
    state-write) promotes a spec out of `failed` once the DB proves a PR really
    shipped — but the customer SUMMARY was already composed + SENT from the same
    stale `all_ms_results` and, with zero PRs surfaced, rendered the FALSE header
    "❌ Couldn't finish — no pull request was opened." (prod spec_084f932 /
    spec_760e1bd0 — the founder's verbatim disaster: "it opened a PR and that
    didn't come back to me"). The stored state is fixed by #583; this closes the
    CUSTOMER-FACING half.

    Returns a bilingual notice naming the durable PR URL(s) ONLY when the summary
    surfaced ZERO PRs (`surfaced_pr_count == 0`) yet at least one PR is durably
    recorded. Returns None otherwise — i.e. when the summary already showed a PR
    (never contradict a truthful summary) or none exists. The copy asserts ONLY
    what the DB proves ("a PR was opened with the work that completed"), so it is
    honest in BOTH promotion arms, including a `partial_success` where sibling
    todos genuinely failed (per fable: never imply the failure report is void).
    Pure; never raises on well-formed input.
    """
    urls = [
        u.strip() for u in (durable_pr_urls or [])
        if isinstance(u, str) and u.strip()
    ]
    if surfaced_pr_count > 0 or not urls:
        return None
    joined = "\n".join(urls)
    return (
        "✅ Update — a pull request WAS opened with the work that completed; "
        "the earlier message missed it:\n" + joined + "\n"
        "✅ تحديث — انفتح Pull Request فعلاً بالشغل اللي خلص، "
        "والرسالة السابقة ما ذكرته:\n" + joined
    )


def reconciled_session_state_after_promotion(
    session_state: str, promoted_spec_state: str, completed_state: str,
) -> str:
    """Session state the row should carry after the finalize honest-promotion.

    When `_n_pr` under-reads to 0 (stale/cross-host `all_ms_results`), finalize
    stamps BOTH the session AND the spec `failed` (the `elif _n_pr == 0` arm) and
    persists the session row FIRST. The honest-promotion block then re-reads durable
    PRs from the DB and lifts the SPEC `failed`|`no_changes_needed` → `partial_success`
    (#583/#586) — but it only ever rewrote the SPEC row, never the session, so the
    session stayed `failed` for a spec that durably shipped a PR (prod spec_701b28
    PR#203 / spec_4d0444 PR#209: session=failed, spec=partial_success, real PR +
    commit_sha). That violates finalize's own partial convention — the `_n_fail>0`
    arm sets the session `completed` for a partial spec ("session state has no
    partial; spec does"). This diverges the admin/ops task record + SISA's own
    evidence mining from the truth.

    Returns `completed_state` ONLY when the session is still `failed` AND the spec
    was promoted to `partial_success`; otherwise the session state unchanged — the
    `no_changes_needed` arm already wrote `completed`, and a genuine honest-fail that
    never shipped a PR is never promoted so never reaches a `partial_success`
    argument here. Internal-honesty/telemetry fix (the customer surface was closed by
    #584's undelivered_pr_notice). Pure; never raises on well-formed input.
    """
    if session_state == "failed" and promoted_spec_state == "partial_success":
        return completed_state
    return session_state


def reproduce_unverified_target_state(
    current_spec_state: str, gate: dict | None,
) -> str | None:
    """Terminal state the REPRODUCE+VERIFY unverified override may write (pure).

    The gate downgrades a bug fix it APPLIED but could NOT prove resolves the
    diagnosed failure to `completed_unverified`. That override must take ONLY a
    would-be-CLEAN `completed` down a notch: `states.py` defines
    `completed_unverified` as an *unproven would-be-clean* bug fix, NOT a
    half-done spec.

    A `partial_success` (a milestone genuinely FAILED → finalize's `_n_fail>0`
    arm, with >=1 PR shipped) is ALREADY the more-honest lower state. The old
    override included `partial_success` in its set and laundered it UP into the
    completion-shaped `completed_unverified`, which (1) erased the half-done
    truth and (2) demoted `spec_auto_review` from a rate-2
    `false_complete_failed_milestone` to a rate-3 `unverified`
    (spec_auto_review.py:148-164) — burying the defect in the owner=unknown
    `completed_unverified` bucket. This mirrors EVERY sibling honest-state
    downgrade in finalize (unjustified-empty / contract / acceptance / honest-
    completion), all of which gate on a still-clean `completed` and never touch
    `partial_success`.

    Returns `completed_unverified` ONLY for a clean `completed` the gate applied
    but could not verify; otherwise None (caller leaves the state unchanged).
    Pure; never raises on well-formed input. The unverified FACT is preserved
    independently via the reproduce_verify receipt on spec.analysis regardless of
    the terminal state, so narrowing here loses no signal.
    """
    if not gate:
        return None
    if (gate.get("apply")
            and gate.get("gated_unverified")
            and current_spec_state == "completed"):
        return "completed_unverified"
    return None


def _session_reply_lang(session: dict) -> str:
    """The session's persisted reply language ('en' default). Never raises."""
    try:
        from v2.orchestration import session_manager as _sm_lang  # noqa: PLC0415
        return _sm_lang.request_reply_lang((session or {}).get("phone") or "", session=session) or "en"  # request-lang-inherit
    except Exception as _lang_err:  # noqa: BLE001
        _v2_log().debug("finalize reply_lang skipped: %s", type(_lang_err).__name__)
        return "en"


def security_advisory_text(findings: str, lang: str = "en") -> str:
    """The breach-class security advisory in ONE language — the session's
    (was always Arabic + English, so an English project got Arabic). PURE."""
    if (lang or "en").startswith("ar"):
        return ("⚠️ مراجعة Squad الأمنية للتغييرات رصدت نقاط لازم تتأكد منها قبل "
                "الدمج (Squad ما عدّل كودك — هاي ملاحظات لإلك):\n" f"{findings}")
    return ("⚠️ Squad's security review of the changes flagged issues to verify before "
            "merge (your code was NOT changed — these are for you):\n" f"{findings}")


async def _finalize_per_todo_pipeline_v2_body(
    *, session: dict, wa_send: Callable,
    _finalize_fp: str, sid: str,
) -> None:
    """The actual finalize logic. Split out from
    `_finalize_per_todo_pipeline_v2` (which now wraps with
    register/unregister via heartbeat) so the lock-tracking lifecycle
    is guaranteed even if the body raises.
    """

    # Re-derive locals from `session` since they were in the wrapper's
    # scope before the split.
    phone = session["phone"]
    channel = session.get("channel", "web") or "web"
    chat_id = session.get("chat_id", phone) or phone

    # Verify-probe workspace deferral (2026-08-11 + 2026-09-30): "PR done ===
    # delete" deletes each checkout before the verify probes read it. Defer while
    # EITHER reproduce-verify OR red→green is on; both off → immediate, as before.
    from v2.agents import redgreen_drain as _rgd  # noqa: PLC0415
    _rv_defer_cleanup = _rgd.defer_cleanup_enabled()
    _deferred_ws_cleanup: list[tuple[str, str]] = []

    v2 = _v2_data_from_session(session)
    completed = v2.get("completed_todos") or []
    # (Disjointness shadow moved to update_spec's terminal chokepoint —
    # 2026-07-22: this body wasn't on every completing path; 0 events in 7d.)

    # ── Hard finalize-gate (2026-05-16) ─────────────────────────────
    # Read the milestones table directly and confirm EVERY milestone
    # under this spec is terminal. If any are still planning/executing,
    # bail — whatever caller drove us here was confused, the actual
    # work is still in flight. Re-firing later from the legitimate
    # path (last todo done / cancel / exhaust) will pass this gate.
    _MS_TERMINAL: set[str] = {"complete", "failed", "cancelled", "skipped"}
    _contract_verdict_box: dict = {}   # filled by the contract gate; re-posted on the PR head
    _spec_id_for_gate = (
        (session.get("data") or {}).get("spec_id")
        or v2.get("spec_id")
        or ""
    )
    if _spec_id_for_gate:
        try:
            from db import get_cursor as _gc  # noqa: PLC0415
            with _gc() as _cur:
                _cur.execute(
                    """
                    SELECT m.id, m.status
                      FROM milestones m
                      JOIN todos t ON t.id = m.todo_id
                     WHERE t.spec_id = %s
                    """,
                    (_spec_id_for_gate,),
                )
                _rows = _cur.fetchall()
            _pending = [
                (r["id"], r["status"])
                for r in (_rows or [])
                if (r["status"] or "").lower() not in _MS_TERMINAL
            ]
            if _pending:
                print(
                    f"[pipeline-v2] finalize REFUSED — spec={_spec_id_for_gate[:14]} "
                    f"has {len(_pending)} non-terminal milestone(s): "
                    f"{[(mid[:14], st) for mid, st in _pending[:5]]} — "
                    f"caller={sid[:12]} drove the pipeline here prematurely; ignoring",
                    flush=True,
                )
                return
        except Exception as _gate_err:
            # ── 2026-05-18 (Phase E: E11) ──
            # Pre-fix: "proceeding unguarded" — re-introduced the exact
            # bug the gate exists to prevent: "Task complete" rendered
            # while N milestones are still planning/executing. Now: on
            # any gate-read failure, return early. Worst case: the
            # recovery sweep re-fires finalize later when the DB is
            # healthy. The customer waits a beat instead of seeing a
            # lie.
            print(
                f"[pipeline-v2] finalize-gate DB check failed — bailing "
                f"(recovery sweep will re-try finalize): {_gate_err}",
                flush=True,
            )
            return

    # Flatten all milestone results across all completed todos, then
    # DEDUPE by (todo_id, project_id) keeping ONLY the latest occurrence.
    # Without this, retry attempts inflate the customer summary:
    # spec_12d9031c3c974625 (2026-05-12) had 1 todo × 1 project but 2
    # completed_todos entries (failed attempt 1 + successful attempt 2).
    # The old code summed both → "Task complete — 1 PR(s) opened covering
    # 2 milestone(s), 1 failed" instead of "1 PR, 1 milestone, 0 failed".
    _latest_ms: dict[tuple, dict] = {}
    _order: list[tuple] = []
    _fcopy.stamp_steps(completed, v2.get("todo_ids") or [])  # step_no/steps_total → summary counts in steps
    for todo_result in completed:
        tid = todo_result.get("todo_id") or ""
        for ms in todo_result.get("milestones") or []:
            key = (tid, ms.get("project_id") or "")
            if key not in _latest_ms:
                _order.append(key)
            _latest_ms[key] = ms  # later writes overwrite earlier (retry success wins)
    all_ms_results: list[dict] = [_latest_ms[k] for k in _order]

    # ── 2026-05-16 P1 #5: reconcile against DB (single source of truth) ──
    # The in-memory `v2.completed_todos` lies under retry/failure (v2 said "9 ok
    # todos" while the milestones table said "11 failed"), so override `ok` +
    # `error` from the DB row — DB is ground truth, v2 a fast-path cache.
    _MS_DB_TERMINAL_OK = {"complete"}
    try:
        from v2.spec import get_milestone as _get_ms_for_reconcile  # noqa: PLC0415
        _reconciled = 0
        for r in all_ms_results:
            mid = r.get("milestone_id") or ""
            if not mid:
                continue
            try:
                _db_row = _get_ms_for_reconcile(mid)
            except Exception:
                _db_row = None
            if not _db_row:
                continue
            _db_status = (_db_row.get("status") or "").lower()
            _db_pr = (_db_row.get("pr_url") or "").strip()
            _db_data = _db_row.get("data") or {}
            _db_err = (
                (_db_data.get("last_error") or "")
                if isinstance(_db_data, dict) else ""
            )
            # 2026-05-20 false-failure fix: ok-ness here is DB STATUS
            # ONLY — do NOT also require a pr_url. This reconcile runs
            # BEFORE the finalize "Open PRs" block below. On the
            # deferred-PR path (defer_push_and_pr / workspace_pool —
            # the standard path now) the executor sets the milestone
            # status='complete' but the PR is opened later, at
            # finalize. So pr_url is ALWAYS empty here for those
            # milestones. The old `and bool(_db_pr)` therefore marked
            # every healthy deferred milestone ok=False → customer saw
            # "❌ failed, 0 PRs" while the PR opened fine seconds later
            # (spec_48c29e3588c343ec / PR Example-Academy/v1API#77).
            # PR-ness is decided by the PR-open block, not by reconcile.
            _db_ok = _db_status in _MS_DB_TERMINAL_OK
            # Mismatch in either direction is worth logging once.
            _was_ok = bool(r.get("ok"))
            if _was_ok != _db_ok:
                _reconciled += 1
                print(
                    f"[pipeline-v2] reconcile mid={mid[:14]} "
                    f"mem_ok={_was_ok} → db_ok={_db_ok} "
                    f"(db_status={_db_status!r} db_pr={(_db_pr or '-')[:40]})",
                    flush=True,
                )
            # DB wins.
            r["ok"] = _db_ok
            if _db_pr:
                r["pr_url"] = _db_pr
            # ── 2026-05-23 (Example/Acme zombie fix) ──
            # Override branch + commit_sha from DB too. The PR-open
            # block below (line ~4455) GATES on `ms.get("branch")` — an
            # empty in-memory branch silently skips the entire project's
            # PR-open path. When the reconciler (recovery_agent.
            # _reconcile_finalize_zombies) discovers a pushed branch
            # from workspace evidence and writes it to milestones.pr_branch,
            # finalize must pick that up here. Pre-fix only pr_url was
            # synced, so the reconciler's branch write was invisible to
            # finalize and no PR ever opened.
            _db_branch = (_db_row.get("pr_branch") or "").strip()
            if _db_branch and not (r.get("branch") or "").strip():
                r["branch"] = _db_branch
            _db_commit = (_db_row.get("commit_sha") or "").strip()
            if _db_commit and not (r.get("commit_sha") or "").strip():
                r["commit_sha"] = _db_commit
            # ── 2026-08-03 false-failure fix (spec_4d436c35 Student Portal) ──
            # A milestone the DB marks `complete` with NO pr, NO branch, and
            # NO commit produced no changes — a no-change SUCCESS, not a
            # failure. But `_format_final_summary`'s singleton renderer falls
            # through to the ❌ "this one didn't land — send the task again"
            # copy for {ok:True, no_diff:False, pr:""}. Stamp no_diff here so
            # it renders "no changes were needed".
            # We key off the ARTIFACTS (no pr/branch/commit), NOT data.no_diff,
            # because a resumer/heal re-drive can complete a milestone WITHOUT
            # stamping the flag — exactly what stranded the Student Portal:
            # db.status='complete' but db.data.no_diff was unset, so the
            # customer saw a hard failure for a project that was correctly
            # done. Deferred-PR milestones carry a commit_sha (PR opens at
            # finalize) so they keep their artifact and are NOT mislabelled.
            _r_has_artifact = bool(
                (r.get("pr_url") or "").strip()
                or (r.get("branch") or "").strip()
                or (r.get("commit_sha") or "").strip()
            )
            if (_db_ok and not _db_pr and not _db_branch and not _db_commit
                    and not _r_has_artifact and not r.get("no_diff")):
                r["no_diff"] = True
                _ndr = (_db_data.get("no_diff_reason")
                        if isinstance(_db_data, dict) else "") or ""
                if _ndr and not (r.get("no_diff_reason") or "").strip():
                    r["no_diff_reason"] = _ndr
                # A no-change success must not carry a stale error into any
                # renderer path.
                if r.get("error"):
                    r["error"] = ""
            if not _db_ok and _db_err and not (r.get("error") or "").strip():
                r["error"] = _db_err[:240]
        if _reconciled:
            print(
                f"[pipeline-v2] finalize: reconciled {_reconciled} milestone(s) "
                f"against DB (in-memory tracker disagreed with milestones.status)",
                flush=True,
            )
    except Exception as _rec_err:
        print(
            f"[pipeline-v2] finalize reconcile failed (proceeding with "
            f"in-memory state — admin panel may diverge): {_rec_err}",
            flush=True,
        )

    # ── DB-completeness pass (2026-06-14 "Done."-on-failure fix) ─────
    # `all_ms_results` is built from `v2.completed_todos` (in-memory),
    # which a todo that FAILED at the planner stage never enters (it's
    # only appended on success / retry-exhaust paths). So a milestone
    # that hard-failed with `planner_emitted_empty_plan` was INVISIBLE
    # to the renderer: the customer saw "Done." with no PR while the DB
    # row was status='failed' (prod spec_62900c430d9c47ff, ms_93d4d405).
    # Fix: union in EVERY terminal milestone from the DB that isn't
    # already represented, so dropped failures surface as ❌ instead of
    # vanishing. DB is ground truth; the in-memory list is a fast-path
    # cache. Never raises — on any error we keep the in-memory list.
    try:
        from v2.spec import list_milestones_for_spec as _lmfs  # noqa: PLC0415
        _spec_id_complete = _resolve_spec_id_for_pool(session) or v2.get("spec_id") or ""
        if _spec_id_complete:
            _seen_mids = {
                (r.get("milestone_id") or "") for r in all_ms_results
            }
            _projs_complete = _sp._load_projects_json("projects") or {}
            _added_missing = 0
            for _dbm in (_lmfs(_spec_id_complete) or []):
                _mid = _dbm.get("id") or ""
                if not _mid or _mid in _seen_mids:
                    continue
                _st = (_dbm.get("status") or "").lower()
                # Only terminal milestones belong in the final summary.
                # The finalize-gate above already guarantees none are
                # non-terminal, but guard anyway.
                if _st not in _MS_TERMINAL:
                    continue
                _pid = _dbm.get("project_id") or ""
                _pname = (
                    (_projs_complete.get(_pid) or {}).get("name")
                    or _dbm.get("title")
                    or "?"
                )
                _ddata = _dbm.get("data") or {}
                _derr = (
                    (_ddata.get("last_error") or "")
                    if isinstance(_ddata, dict) else ""
                )
                _is_ok = _st == "complete"
                all_ms_results.append({
                    "ok": _is_ok,
                    "milestone_id": _mid,
                    "project_name": _pname,
                    "project_id": _pid,
                    "pr_url": (_dbm.get("pr_url") or "").strip(),
                    "branch": (_dbm.get("pr_branch") or "").strip(),
                    # Carry commit_sha + no_diff, else empty_completion_guard flags
                    # this union-added row as empty (wrong partial_success). no_diff
                    # is _is_ok-gated: data is merge-only jsonb, so a FAILED row can
                    # hold stale no_diff=true that would mask the ❌. #397 class.
                    "commit_sha": (_dbm.get("commit_sha") or "").strip(),
                    "no_diff": bool(_is_ok and isinstance(_ddata, dict) and _ddata.get("no_diff")),
                    # Same #410 trap for the verified stamp: _is_ok-gated AND
                    # no_diff-gated (a verified flag can't outlive its claim on a
                    # re-failed merge-only row), and explicitly carried — this
                    # union pass rebuilds rows with a FIXED key set, so without
                    # these two keys the spec_4092b8c exemption (and the honest
                    # suspect copy's reason) never applies to DB-reconciled rows.
                    "no_change_verified": bool(
                        _is_ok and isinstance(_ddata, dict)
                        and _ddata.get("no_diff")
                        and _ddata.get("no_change_verified")),
                    "no_diff_reason": (
                        str(_ddata.get("no_diff_reason") or "")
                        if (_is_ok and isinstance(_ddata, dict)
                            and _ddata.get("no_diff")) else ""),
                    "no_changes": False,
                    "error": "" if _is_ok else (_derr[:240] or "this step didn't complete"),
                    **_fcopy.step_fields(_dbm.get("todo_id") or "", v2.get("todo_ids") or []),
                })
                _seen_mids.add(_mid)
                _added_missing += 1
            if _added_missing:
                print(
                    f"[pipeline-v2] finalize: added {_added_missing} milestone(s) "
                    f"from DB that were missing from the in-memory tracker "
                    f"(dropped failures would otherwise render as 'Done.')",
                    flush=True,
                )
    except Exception as _complete_err:
        print(
            f"[pipeline-v2] finalize DB-completeness pass failed "
            f"(proceeding; a failed milestone may be under-reported): "
            f"{_complete_err}",
            flush=True,
        )

    # ── Empty-plan-with-sibling-PR ⇒ no-change, NOT a failure ────────
    # An over-decomposed spec sometimes emits a SECOND milestone for the SAME
    # project whose actual fix already landed in a sibling milestone's PR (prod
    # spec_963d4224: two v1 milestones, one shipped PR #239, the other — "…the
    # upload client retries…" — had nothing left to change). The planner then
    # finds no concrete change and hard-fails with planner_emitted_empty_plan →
    # the customer gets the alarming "didn't land" for work that DID ship. When
    # a project has BOTH a shipped PR and an empty-plan failure, the empty plan
    # is a legitimate no-change here, not a failure — reclassify it so it never
    # renders as ❌. Precise (only softens when the work demonstrably landed);
    # never raises.
    try:
        _n_soft = reclassify_empty_plan_with_sibling_pr(all_ms_results)
        if _n_soft:
            _v2_log().info("finalize.empty_plan_softened", count=_n_soft)
    except Exception as _ep_err:  # noqa: BLE001
        _v2_log().debug("finalize.empty_plan_reconcile_skipped",
                        error=type(_ep_err).__name__)

    # ── Open PRs at finalize ───────────────────────────────────────
    # Two triggers:
    #   1. preview_gate_before_pr — legacy gate (executor pushed but
    #      didn't open PRs; this opens them after the customer's ✅).
    #   2. workspace_pool (L-heavy) — executor never pushed; we push
    #      the local accumulated branch FIRST, then open the PR.
    # Both produce one PR per project (last branch per project wins).
    # Per-PR billing fires per `feedback_billing_per_pr.md`.
    _open_prs_at_finalize = (
        _sp.preview_gate_before_pr_enabled()
        or True
    )
    if _open_prs_at_finalize:
        spec_id_for_pool = _resolve_spec_id_for_pool(session)
        if not spec_id_for_pool:
            print(
                f"[pipeline-v2] L-heavy finalize: spec_id unresolved for "
                f"sid={sid[:14]} — skipping push+PR (would reach wrong workspace)",
                flush=True,
            )
            spec_id_for_pool = ""
        all_projects = _sp._load_projects_json("projects") or {}
        # Map project_id → (last_milestone, last_branch). Walk in order
        # so the final completed_todo's milestone for each project wins.
        last_per_project: dict[str, dict] = {}
        # ── Pre-PR build-round review gate (opt-in per tenant) ──────────
        # When armed (flag build_round_requires_approval=on), ask the
        # tenant super-admins whether to run the build round or skip to
        # the PR. Parks awaiting_approval + returns when it opens; the
        # resumer's finalize_build branch re-enters finalize once the
        # reviewer replies, and we read the recorded decision below to
        # override _pf_enabled. None = flag off → unchanged behavior.
        _build_round_decision = await _maybe_open_build_round_gate(
            session=session, all_ms_results=all_ms_results,
            spec_id=_spec_id_for_gate, wa_send=wa_send,
            phone=phone, channel=channel, chat_id=chat_id,
        )
        if _build_round_decision == "__parked__":
            return
        # All milestones per project (in completion order) so the PR body
        # can describe every change in a coalesced same-project PR, not
        # just the last milestone.
        milestones_per_project: dict[str, list[dict]] = {}
        # ── 2026-06-02 cross-host workspace-locality fix ──
        # Pre-fix the loop ONLY checked that `branch` was set, not that
        # the milestone actually succeeded. A failed milestone (executor
        # died mid-execution; in this case the host went away taking the
        # `.git` with it — L-heavy workspaces live on per-host local FS,
        # not shared storage) STILL had `branch` populated because the
        # executor created the branch locally before crashing. Finalize
        # then tried to push the dead branch, scheduled the push on any
        # available worker, and inevitably picked a host that didn't
        # own the workspace → "workspace has no .git (no commits to
        # push)". Live failure 2026-06-02: spec_7f4ea785b8424b6a
        # proj_7bfc5c76d72f branch squadcode/20260602-171204-ewuc.
        # Workspace + commits were intact on host 107.20.110.152, but
        # finalize ran on 13.220.56.95 and the push failed there.
        # Fix: gate finalize push on `ok=True` AND a real commit_sha —
        # a milestone without either wasn't a real completion regardless
        # of what `branch` says. The skipped project gets a per-project
        # failure in the final summary (via _annotate_finalize_failure
        # at the executor layer); it won't try to push at finalize.
        # ── 2026-06-04 partial-success finalize (Bug 3) ────────────────
        # Pre-fix this filtered out EVERY milestone with `ok=False` —
        # even ones with a real commit_sha + remote branch (the cross-
        # host workspace loss shape: executor wrote commits to the
        # remote, the in-memory ok flag flipped False on a host-switch
        # race, and the rest of the spec's successful work was
        # orphaned because finalize never pushed/PR-opened them).
        # spec_5cc8cbda543e4d2e on 2026-06-03 ate 80 min of wall time
        # this way.
        #
        # New rule: a milestone with branch + commit_sha is durable on
        # the remote regardless of in-memory ok. The cross-host fix in
        # `_lheavy_push_branch` (commit 6ed493b) reclones from remote
        # when local workspace is missing, so finalize CAN ship these.
        # Only skip when there's NO evidence of real work at all
        # (no branch OR no commit_sha) — those are true failures.
        for todo_result in completed:
            for ms in todo_result.get("milestones") or []:
                pid = ms.get("project_id") or ""
                if not pid or not (ms.get("branch") or ""):
                    continue
                _ms_ok = bool(ms.get("ok"))
                _has_commit = bool(ms.get("commit_sha") or "")
                if not _ms_ok and not _has_commit:
                    # Truly failed — no branch, no commit, no evidence
                    # of durable work on the remote.
                    print(
                        f"[pipeline-v2] finalize: skipping failed milestone "
                        f"project={pid[:14]} mid={(ms.get('milestone_id') or '')[:14]} "
                        f"branch={ms.get('branch')} — ok=False AND no "
                        f"commit_sha; nothing to push",
                        flush=True,
                    )
                    continue
                if not _ms_ok and _has_commit:
                    # ── Partial-success promotion ──
                    # In-memory ok=False but DB / executor recorded a
                    # real commit. Treat as durable-success: the
                    # remote-first push (Phase root fix) reclones from
                    # the remote, opens the PR, and the rollup at the
                    # end of finalize emits `partial_success` if other
                    # milestones in this spec failed.
                    print(
                        f"[pipeline-v2] finalize: PROMOTING partial-success "
                        f"milestone project={pid[:14]} "
                        f"mid={(ms.get('milestone_id') or '')[:14]} "
                        f"branch={ms.get('branch')} "
                        f"commit={(ms.get('commit_sha') or '')[:10]} — "
                        f"ok=False but has commit_sha; remote branch IS "
                        f"the source of truth, opening PR.",
                        flush=True,
                    )
                last_per_project[pid] = ms
                milestones_per_project.setdefault(pid, []).append(ms)

        # ── Per-project finalize, parallelized (2026-05-18 founder ask) ──
        # Before: sequential `for` loop over projects → preflight + push +
        # PR for project A finished before project B started. For a 2-todo
        # task spanning 2 projects with ~10-min Angular/.NET builds each,
        # that's ~20 min of serial CodeBuild waits.
        #
        # Invariant: by the time we reach finalize, ALL todos are
        # complete (enforced by the finalize-gate at line ~2300).
        # Each project's accumulated branch is independent — different
        # repos OR different branches in the same repo. Preflight + push
        # + PR for project A has no dependency on project B's outcome.
        # Per-project state mutations target ONLY that project's
        # `last_ms` dict + that project's milestone row + that project's
        # workspace path → no shared mutable state across the async
        # branches.
        #
        # Failure isolation: `return_exceptions=True` so one project
        # crashing doesn't cancel its siblings. Per-project errors are
        # captured via `_annotate_finalize_failure` (mutates only that
        # project's last_ms) and surface in the final summary.
        async def _finalize_one_project(pid: str, last_ms: dict) -> None:
            # Skip if a PR was somehow already opened (defensive — gate
            # path shouldn't have any, but legacy paths might).
            if last_ms.get("pr_url"):
                return

            project = all_projects.get(pid) or {}
            branch = (last_ms.get("branch") or "").strip()
            if not branch:
                return
            # Customer-controlled toggle: per-project override > tenant
            # default > True. When disabled, customer accepts build
            # responsibility — skip straight to push + PR.
            from v2.preflight_policy import is_preflight_enabled  # noqa: PLC0415
            _pf_enabled = is_preflight_enabled(
                project=project,
                tenant_id=project.get("tenant_id", "") or session.get("tenant_id", "") or "",
            )
            # Pre-PR build-round review gate (opt-in) overrides the
            # static preflight toggle with the reviewer's per-spec
            # decision. None → leave the static toggle untouched.
            if _build_round_decision == "build":
                _pf_enabled = True
            elif _build_round_decision == "skip":
                _pf_enabled = False

            if not (_fnw_defer := __import__("v2.orchestration.final_no_wait", fromlist=["_"]).defer_at_finalize(spec_id_for_pool, pid, project, session, _pf_enabled)) and _pf_enabled:   # final-no-wait
                _pf_ok, _pf_err = await _lheavy_run_preflight(
                    spec_id=spec_id_for_pool,
                    project_id=pid,
                    project=project,
                    branch=branch,
                )
                if not _pf_ok:
                    _annotate_finalize_failure(
                        last_ms=last_ms,
                        stage="preflight",
                        reason=_pf_err,
                        project_id=pid,
                        branch=branch,
                    )
                    return

                # Keep the customer in the loop — the build can take minutes; without
                # this the channel goes silent between "running checks" and the summary.
                if not _todo_reactions_enabled():
                    await _safe_send(wa_send, phone, _progress.say(
                        session, "build_passed", name=project.get('name') or pid), channel, chat_id)
            elif _fnw_defer or await __import__("v2.build_proof", fromlist=["_"]).prove_at_finalize(
                    spec_id_for_pool, pid, project, branch, _lheavy_run_preflight,
                    project.get("tenant_id", "") or session.get("tenant_id", "") or ""):
                pass   # Squad builds it itself despite the toggle; the gate judges the verdict
            else:
                _sgate.record_build(spec_id_for_pool, pid, "toggle_off")  # build check OFF ≠ evidence
                print(
                    f"[pipeline-v2] preflight skipped (customer toggle) "
                    f"project={pid[:14]} spec={spec_id_for_pool[:14]}",
                    flush=True,
                )
                if not _todo_reactions_enabled():
                    await _safe_send(wa_send, phone, _progress.say(
                        session, "build_skipped", name=project.get('name') or pid), channel, chat_id)

            _push_ok, _push_err = await _lheavy_push_branch(
                spec_id=spec_id_for_pool,
                project_id=pid,
                project=project,
                branch=branch,
                # 2026-06-03 cross-host recovery: when finalize lands
                # on a host whose workspace was wiped, the push helper
                # checks the remote against this sha and no-ops if the
                # per-todo push already made the work durable.
                expected_commit_sha=(last_ms.get("commit_sha") or ""),
            )
            if not _push_ok:
                _annotate_finalize_failure(
                    last_ms=last_ms,
                    stage="push",
                    reason=_push_err,
                    project_id=pid,
                    branch=branch,
                )
                return

            # Resolve the real spec title (Bug 1, 2026-05-26 audit).
            # Previously hardcoded `spec_title=""` → fell through to the
            # per-todo `_commit_title` in claude_runner.render_pr_body,
            # so multi-todo PRs took the LAST todo's commit message as
            # the PR title instead of the spec intent. V1 path
            # (spec_pipeline.py:4329-4332) resolves this correctly; V2
            # never did. Source preference:
            #   1) session.data['spec_title']  — orchestrator-set
            #   2) session.data['intent']      — parsed spec intent
            #   3) spec.user_message[:120]     — original customer text
            #   4) ""                          — fallback to old behavior
            _sess_data = session.get("data") if isinstance(session, dict) else None
            if not isinstance(_sess_data, dict):
                _sess_data = {}
            _resolved_spec_title = (
                str(_sess_data.get("spec_title") or "").strip()
                or str(_sess_data.get("intent") or "").strip()[:120]
            )
            if not _resolved_spec_title:
                # Last resort: pull from the spec row itself. Cheap DB
                # hit, only happens when session.data didn't carry the
                # title (older specs, revise flows, etc.).
                try:
                    _spec_id_lookup = _resolve_spec_id_for_pool(session) or ""
                    if _spec_id_lookup:
                        from v2.spec import get_spec as _get_spec_for_title  # noqa: PLC0415
                        _spec_row = _get_spec_for_title(_spec_id_lookup) or {}
                        _resolved_spec_title = str(
                            _spec_row.get("user_message") or "",
                        ).strip()[:120]
                except Exception:
                    pass

            # Layer A of the finalize PR-open ZOMBIE fix (2026-07-10):
            # bounded retry with LOUD structured logging. Idempotent —
            # `_open_pr_after_final_approval` runs `_find_open_pr` first,
            # so a retry after a transient failure that DID open the PR
            # returns the existing PR and never double-opens.
            pr_url, err = await _open_pr_after_final_approval_with_retry(
                session=session, project_id=pid, project=project,
                mid=last_ms.get("milestone_id") or "",
                branch=branch,
                final_result={
                    "preview_url":   last_ms.get("preview_url", ""),
                    "diff_stat":     last_ms.get("diff_stat", ""),
                    "files_changed": _pbt_union(milestones_per_project.get(pid, [last_ms]), last_ms),  # pr-files-union
                },
                spec_title=_resolved_spec_title,
                milestone_ids=[
                    m.get("milestone_id") or ""
                    for m in milestones_per_project.get(pid, [last_ms])
                    if m.get("milestone_id")
                ],
            )

            if pr_url:
                # Mutate the milestone in place AND mark milestone row
                # complete with PR URL so the rollup formatter picks
                # it up. Per-PR billing fires only on success.
                last_ms["pr_url"] = pr_url
                # 2026-05-20 false-failure fix: an open PR IS the
                # definition of milestone success. Authoritatively set
                # ok=True and clear any stale error here, so a wrong
                # `ok=False` left over from an earlier step (e.g. the
                # DB reconcile that runs before this block) can never
                # make a milestone with a live PR render as failed.
                last_ms["ok"] = True
                last_ms.pop("error", None)
                try:
                    _sp.update_milestone_status(
                        last_ms.get("milestone_id") or "",
                        status="complete",
                        pr_url=pr_url,
                        pr_branch=branch,
                        commit_sha=last_ms.get("commit_sha", ""),
                        error="",
                    )
                except Exception as _mu_err:
                    print(
                        f"[pipeline-v2] update_milestone_status failed "
                        f"after PR open ({pr_url}): {_mu_err}",
                        flush=True,
                    )
                await __import__("v2.orchestration.final_no_wait", fromlist=["_"]).bounded("route_check", _fc.after_pr_open(  # PR-ready notice NOW (2026-11-02), then the one route check on the PR head
                    project_id=pid, project=project, branch=branch, pr_url=pr_url, spec_id=_spec_id_for_gate,
                    verdict=_contract_verdict_box, session=session, resolve_repo_full_and_token=_resolve_repo_full_and_token,
                    log=_v2_log, fallback_sha=last_ms.get("commit_sha", "") or ""), spec_id=_spec_id_for_gate, tenant_id=str(session.get("tenant_id") or ""))   # final-no-wait
                # ── 2026-05-24 bundled-sibling PR attribution ──
                # When workspace-pool stacks N todos for this project
                # onto this branch, only `last_ms` got the PR open
                # call above. Every sibling milestone whose commits
                # are on the SAME branch is ALSO in this PR — give
                # them the pr_url too, in-memory + DB, so the summary
                # doesn't render them as phantom failures (S-DVBS9E).
                _attributed = _propagate_pr_url_to_bundled_siblings(
                    pr_url=pr_url,
                    project_id=pid,
                    branch=branch,
                    last_ms=last_ms,
                    all_ms_results=all_ms_results,
                    db_update=_sp.update_milestone_status,
                )
                if _attributed:
                    print(
                        f"[pipeline-v2] attributed PR {pr_url} to "
                        f"{len(_attributed)} bundled sibling(s): "
                        f"{[m[:14] for m in _attributed]}",
                        flush=True,
                    )
                _sp._emit_billing_event_for_approved_pr(
                    session=session, project_id=pid,
                    mid=last_ms.get("milestone_id") or "",
                    pr_url=pr_url,
                    files_changed=last_ms.get("files_changed", []),
                )
                # ── Workspace memory: persist completion so future specs
                # can learn. Wiring was lost in the 2026-04-28
                # session_orchestrator deprecation; the v2 pipeline had
                # been shipping PRs blind to workspace history ever
                # since (last write was 2026-04-17 before this hook
                # restored it). Best-effort: never fail the spec on a
                # memory write. One row per bundled milestone so each
                # todo gets its own searchable entry.
                for _ms_for_mem in milestones_per_project.get(pid, [last_ms]):
                    try:
                        _persist_milestone_memory(
                            ms=_ms_for_mem,
                            pr_url=pr_url,
                            session=session,
                            project=project,
                        )
                    except Exception as _mem_err:
                        print(
                            f"[workspace_memory] write skipped for "
                            f"{_ms_for_mem.get('milestone_id', '')[:14]}: "
                            f"{type(_mem_err).__name__}: {_mem_err}",
                            flush=True,
                        )
                if _rv_defer_cleanup:
                    # Keep the checkout alive for the verify probes (reproduce
                    # + red→green); drained right after the gate runs.
                    _deferred_ws_cleanup.append((spec_id_for_pool, pid))
                else:
                    await asyncio.to_thread(_ws_pool.cleanup_workspace, spec_id_for_pool, pid)
            else:
                # PR-open exhausted its bounded retries. Four cases:
                _commit_sha = str(last_ms.get("commit_sha") or "").strip()
                from v2.orchestration import deploy_scope_notice as _dsn  # noqa: PLC0415,E501
                from v2.orchestration.pr_base_guard import err_is_no_base as _err_is_no_base  # noqa: PLC0415,E501
                # ── Out-of-scope CI/CD/deploy artifacts ──
                # FIRST case — takes precedence over the pending/zombie branch ONLY when
                # the branch PROVABLY shipped nothing. When a plan's entire change set is
                # NEW deploy/CI/infra files SquadCode strips at commit time (the
                # 2026-09-08 EB-hijack boundary), the branch ends 0 commits ahead of main
                # → "returned no URL" → the customer would otherwise be told "didn't land
                # — send again" forever (prod spec_3f7eeff5: 3× futile).
                # should_mark_deploy_scope gates on BOTH an all-out-of-scope create-only
                # plan AND a proven 0-commits-ahead branch (injected
                # _branch_has_commits_vs_base): on real commits / ambiguity it returns
                # False → we FALL THROUGH to the legacy no_base → pending/zombie →
                # annotate chain, so a transient failure on real in-scope work (e.g. an
                # EDIT to an existing workflow, which ships) is never retired as out of
                # scope.
                _ds_blocked = False
                from v2.orchestration.finalize_recovery import (  # noqa: PLC0415,E501
                    _branch_has_commits_vs_base as _ds_ahead,
                )
                from v2.spec import get_milestone as _ds_get_ms  # noqa: PLC0415
                _ds_blocked = await _dsn.should_mark_deploy_scope(
                    last_ms=last_ms, project=project, branch=branch,
                    get_milestone=_ds_get_ms, branch_has_commits_ahead=_ds_ahead,
                )
                if _ds_blocked:
                    await _mark_finalize_pr_blocked_deploy_scope(
                        last_ms=last_ms,
                        project=project,
                        project_id=pid,
                        branch=branch,
                        all_ms_results=all_ms_results,
                        wa_send=wa_send, phone=phone,
                        channel=channel, chat_id=chat_id,
                    )
                elif _err_is_no_base(err) and branch and _commit_sha:
                    # ── Empty-repo "no base branch" ──
                    # The work shipped but the customer's repo has no base branch
                    # to open a PR against. NOT retryable (never auto-fail): keep
                    # the milestone complete, stamp a distinct marker, surface the
                    # actionable bilingual notice, and flag the milestones so the
                    # rollup renders partial_success (never the no_changes lie). The
                    # rollup detects the flag on all_ms_results — no nonlocal needed.
                    await _mark_finalize_pr_blocked_no_base(
                        last_ms=last_ms,
                        project=project,
                        project_id=pid,
                        branch=branch,
                        commit_sha=_commit_sha,
                        all_ms_results=all_ms_results,
                        wa_send=wa_send, phone=phone,
                        channel=channel, chat_id=chat_id,
                    )
                elif branch and _commit_sha:
                    # ── The finalize PR-open ZOMBIE (Layer A, 2026-07-10) ──
                    # The WORK shipped: branch + commit are durable on
                    # GitHub. Only the PR-open API call failed. Do NOT
                    # silently leave the milestone complete-with-no-PR
                    # (the old dead-end that stranded spec_1caca65b for
                    # 30 min) and do NOT auto-fail work that landed.
                    # Instead persist a RECOVERABLE marker so the periodic
                    # sweep (recovery_agent._reconcile_pr_open_zombies)
                    # auto-opens the missing PR — the same thing `/heal`
                    # does, on the timer, no human needed. The milestone
                    # STAYS `complete`; the sweep matches it structurally
                    # (complete + branch + commit + no PR).
                    _mark_finalize_pr_pending(
                        last_ms=last_ms,
                        reason=err,
                        branch=branch,
                        commit_sha=_commit_sha,
                    )
                else:
                    # No pushed evidence → the work never made it to
                    # GitHub. This is a genuine finalize failure, not a
                    # recoverable zombie. Annotate as before so the
                    # rollup shows the operator/customer the cause.
                    # Workspace is KEPT for manual debug.
                    _annotate_finalize_failure(
                        last_ms=last_ms,
                        stage="pr_open",
                        reason=err,
                        project_id=pid,
                        branch=branch,
                    )

        # ── Phase 6: cross-todo contract verifier ──────────────────────
        # Before opening ANY PR, verify every cross-todo contract is
        # consistent: producer's actual endpoint registration must
        # match consumer's actual call. Divergence (e.g. producer
        # registered POST /v1/foo, consumer calls POST /v1/bar)
        # blocks the ENTIRE spec — atomic gate: all PRs open or none.
        #
        # Shadow mode (default): log violations, proceed. Operator
        # sees telemetry without spec failures. Flip to strict via
        # contract-enforce-mode strict after a week of clean
        # shadow logs.
        try:
            from v2.contracts.schema import (  # noqa: PLC0415
                resolve_contract_todo_ids as _resolve_ids,
            )
            from v2.contracts.verifier import (  # noqa: PLC0415
                verify_spec_finalize as _verify_finalize,
            )
            # Contracts read DURABLE-FIRST (2026-06-13): the specs.contracts
            # column survives session expiry; session.data is the fallback
            # for in-flight specs whose row predates this column. The
            # session locations stay so a spec mid-revise still verifies.
            _ct_sess_data = session.get("data") if isinstance(session, dict) else None
            if not isinstance(_ct_sess_data, dict):
                _ct_sess_data = {}
            _ct_durable: list = []
            if _spec_id_for_gate:
                try:
                    from v2.spec import get_spec as _get_spec_ct  # noqa: PLC0415
                    _spec_row_ct = _get_spec_ct(_spec_id_for_gate)
                    _row_contracts = (_spec_row_ct or {}).get("contracts")
                    if isinstance(_row_contracts, list):
                        _ct_durable = _row_contracts
                except Exception as _ct_dur_err:  # noqa: BLE001
                    print(
                        f"[pipeline-v2] durable contracts read failed "
                        f"(non-fatal, falling back to session): "
                        f"{type(_ct_dur_err).__name__}",
                        flush=True,
                    )
            _ct_candidates = (
                _ct_durable,
                (_ct_sess_data.get("spec") or {}).get("contracts"),
                (_ct_sess_data.get("parsed_spec") or {}).get("contracts"),
                _ct_sess_data.get("contracts"),
            )
            _ct_contracts = next(
                (c for c in _ct_candidates if isinstance(c, list) and c),
                [],
            )
            _ct_http = _fc.has_http_contracts(_ct_contracts)   # HTTP-typed only (2026-09-06)
            if not _ct_http and last_per_project:
                # No HTTP contract (single-project spec, or only a derived shared_dto the
                # verifier skips): consumer calls must still resolve to a route the tenant
                # serves — GREEN when the check ran clean, RED on `route_not_served`.
                _zc = await _fc.zero_contract_route_pass(
                    session=session, milestones_per_project=milestones_per_project,
                    all_projects=all_projects, spec_id=_spec_id_for_gate,
                    publish=_publish_contract_statuses, completed_todos=completed,
                    notify=lambda _t: _safe_send(wa_send, phone, _t, channel, chat_id),
                    verdict_box=_contract_verdict_box, log=_v2_log,
                    resolve_repo_full_and_token=_resolve_repo_full_and_token,
                    degraded=_fc.spec_contracts_were_waived(_spec_id_for_gate, session),
                )
                # …and the honest-state gate must SEE them. `_xspec_catches` was
                # only ever filled on the HTTP-contract branch, so a zero-contract
                # spec told the customer "Marked partial" while the spec was
                # recorded `completed` (2026-09-07 hunt).
                _xspec_catches = list((_zc or {}).get("catches") or [])
            if _ct_http and last_per_project:
                # ── BLOCKER 1B fix (2026-06-12): resolve stable todo_id on
                # the contract parties before verifying. Finalize reads
                # contracts straight from session.data where parties still
                # carry todo_id="" — without this the verifier's _lookup
                # falls back to todo_idx, which has a 0-based(authoring) vs
                # whatever-finalize-keys-by skew. Build idx→todo_id from the
                # milestone dicts (each carries both now) and stamp it,
                # exactly as the executor commit gate does. ──
                _idx_to_id = _fc.finalize_todo_index(completed, milestones_per_project)
                if _idx_to_id:
                    _ct_contracts = _resolve_ids(_ct_contracts, _idx_to_id)

                # Collect per-todo diffs + per-todo projects from the
                # accumulated milestone results. Key by BOTH todo_id (the
                # verifier's _lookup tries it first) and todo_idx (fallback
                # for any unresolved party) so the join is robust.
                _ct_todo_diffs, _ct_todo_projects = _fc.collect_finalize_todo_diffs(
                    milestones_per_project, all_projects, completed)
                _ct_tenant, _ct_ws = _fc.tenant_and_workspace(session)
                # PENDING first: a crash anywhere below must leave the PR
                # "waiting for status", never status-less (2026-09-06 audit D7).
                _rc.start(_contract_verdict_box)   # receipts: gate latency + cost window
                await _fc.publish_pending_early(milestones_per_project, all_projects,
                                                _spec_id_for_gate, _resolve_repo_full_and_token, _v2_log)
                _ct_result = _verify_finalize(
                    contracts=_ct_contracts, todo_diffs=_ct_todo_diffs,
                    todo_projects=_ct_todo_projects, tenant_id=_ct_tenant,
                    producer_routes_lookup=_fc.atlas_producer_routes_lookup(_ct_tenant),
                    party_full_files=(_finalize_full_files(session, _spec_id_for_gate, _ct_todo_diffs, _xspec_party_index(milestones_per_project), _ct_contracts) or None),
                    service_catalog=_fc.service_catalog(all_projects, _ct_todo_projects))
                print(
                    f"[pipeline-v2] finalize contract gate "
                    f"mode={_ct_result.enforce_mode} ok={_ct_result.ok} "
                    f"checked={_ct_result.contract_ids_checked}",
                    flush=True,
                )
                # Relocked / reconciled contracts are persisted + recorded as
                # explicit `contract_relock` events.
                _fc.persist_relocks(_spec_id_for_gate, _ct_result, _ct_contracts, session)
                # (The cross-spec registry write moved BELOW the audits + STEP C —
                # `_fc.register_verified_contracts` — so a ghost never grounds
                # the next spec; 2026-09-06 refutation.)
                # ── Cross-spec CONSUMER audit (ghost / field-drift) ─────────
                # The registry is written above but was NEVER read at finalize
                # (only spec-gen read it), so cross-project drift like spec_9b1888
                # (panel called POST /bundleofferreport vs a backend that
                # registered GET /bundle-offer-purchases) was invisible. This
                # reads the registry back per consumer. OBSERVABILITY ONLY —
                # never blocks (I1); the helper logs + never raises.
                from v2.contracts.contract_registry import (  # noqa: PLC0415
                    run_finalize_consumer_audit,
                )
                _xa = run_finalize_consumer_audit(
                    tenant_id=_ct_tenant, workspace_id=_ct_ws,
                    contracts=_ct_contracts,
                    todo_diffs=_ct_todo_diffs,
                    todo_projects=_ct_todo_projects,
                    spec_id=_spec_id_for_gate,
                )
                _xspec_checked = int(_xa.get("checked") or 0)
                _xspec_catches = list(_xa.get("catches") or [])
                # ── STEP C: two-sided treaty verify + internal REPAIR ───────
                # The audit above is observability-only. This is the GUARANTEE:
                # for cross-project HTTP endpoints, verify BOTH sides against
                # the frozen treaty and, on drift, INTERNALLY re-run the drifted
                # todo (bounded) until it conforms (REPAIR > BLOCK, I3). Never
                # blocks the customer (I1) — worst case is an honest note.
                # Delegated to keep the god-function footprint minimal.
                _xspec_enforce = await __import__("v2.orchestration.final_no_wait", fromlist=["_"]).bounded("xspec_repair", _run_xspec_enforce_repair(
                    session=session, wa_send=wa_send,
                    contracts=_ct_contracts, todo_diffs=_ct_todo_diffs,
                    todo_projects=_ct_todo_projects,
                    milestones_per_project=milestones_per_project,
                    all_projects=all_projects, spec_id=_spec_id_for_gate, ct_result=_ct_result,
                ), default=__import__("v2.orchestration.final_no_wait", fromlist=["_"]).xspec_timed_out(), spec_id=_spec_id_for_gate, tenant_id=str(session.get("tenant_id") or ""))   # final-no-wait
                # A REPAIRED spec is judged on the repaired diffs (gate + audits re-run),
                # never on the stale pre-repair divergence (2026-09-06 refutation).
                _ct_result, _xspec_catches, _ct_todo_diffs = _fc.reverify_after_repair(
                    _ct_result, _xspec_enforce, _ct_contracts, _ct_todo_diffs, _ct_todo_projects,
                    tenant_id=_ct_tenant, workspace_id=_ct_ws, spec_id=_spec_id_for_gate,
                    catches=_xspec_catches, verify=_verify_finalize,
                    lookup=_fc.atlas_producer_routes_lookup(_ct_tenant))
                # ── "حط احمر": post the contract-compliance status on every PR.
                # RED when a cross-project treaty is still violated after repair
                # (residual drift or a surviving ghost/never-built audit catch),
                # GREEN otherwise. Information only (SquadCode never sets branch
                # protection) — no finalize reorder, no limbo/zombie; the
                # customer sees the verdict on the PR.
                # Within-spec field-name drift must also hold the PR. Today
                # _ct_result.dto_mismatches (contract says X, producer returns Y)
                # are telemetry-only, so a green-build/wrong-field todo can ship.
                # Convert real code-vs-code drift into blocking `field_drift`
                # catches (already in contract_status.contracts_ok's RED set) so
                # the contract check turns RED on the PR — never blocks the
                # customer conversation (I1-correct). Enforced directly. No raise.
                try:
                    from v2.contracts import conformance as _conf  # noqa: PLC0415
                    _conf_catches = _conf.dto_mismatches_to_catches(
                        _ct_result.dto_mismatches or [])
                    if _conf_catches:
                        _v2_log().info("contract_conformance_field_drift",
                                       n=len(_conf_catches))
                        _xspec_catches = list(
                            locals().get("_xspec_catches", [])) + _conf_catches
                except Exception as _cf_err:  # noqa: BLE001
                    _v2_log().warning("contract_conformance_skipped",
                                      error=str(_cf_err))
                # ── ENFORCE route-existence for http-contract specs (flag
                # route_existence_enforce, default OFF; master route_existence
                # must also be on). A consumer call NOT governed by a contract
                # that hits a route no producer serves (spec_0679d9ffd
                # bulk-certificate POST /api/courses/grantcertificatelist,
                # partial_success; spec_b1ea9dae5 B2B sub-library) is SHADOW-only
                # for contract-carrying specs today → the broken feature ships.
                # Merge its route_not_served catches into the SAME compliance
                # verdict so the contract check turns RED on the PR —
                # exactly what zero_contract_route_pass already does for specs
                # without an http contract. Detection stays fleet-wide shadow;
                # only the founder-tenant enforce flag flips the hold on. I1: no raise.
                try:
                    from v2 import route_existence_enforce as _ree  # noqa: PLC0415
                    if _ree.mode(_ct_tenant) == "apply":
                        _ree_catches = _ree.residual_route_catches(
                            tenant_id=_ct_tenant, todo_diffs=_ct_todo_diffs,
                            todo_projects=_ct_todo_projects,
                            extra_projects=_fc.tenant_projects_for_route_pool(
                                all_projects, _ct_tenant))
                        if _ree_catches:
                            _v2_log().warning(
                                "route_existence_enforce_held",
                                spec=(_spec_id_for_gate or "?")[:14],
                                n=len(_ree_catches),
                                endpoints=[c.get("endpoint") for c in _ree_catches][:6])
                            _xspec_catches = list(
                                locals().get("_xspec_catches", []) or []) + _ree_catches
                except Exception as _ree_err:  # noqa: BLE001
                    _v2_log().warning("route_existence_enforce_skipped",
                                      error=str(_ree_err))
                _xspec_catches = _fc.capture_verdict(   # gate failures → catches; verdict kept for the PR-head re-post
                    _contract_verdict_box, _ct_result, _ct_contracts, _xspec_enforce,
                    list(locals().get("_xspec_catches", []) or []))
                _xspec_enforce, _xspec_catches = await _jc.finalize_hook(_contract_verdict_box, _xspec_enforce, _xspec_catches, contracts=_ct_contracts, todo_diffs=_ct_todo_diffs, todo_projects=_ct_todo_projects, full_files=lambda: _finalize_full_files(session, _spec_id_for_gate, _ct_todo_diffs, _xspec_party_index(milestones_per_project), _ct_contracts), spec_id=_spec_id_for_gate, catalog=_fc.service_catalog(all_projects, _ct_todo_projects))  # P4 Jev grey zone (shadow)
                _dx.attach(_contract_verdict_box, contracts=_ct_contracts, todo_diffs=_ct_todo_diffs, all_projects=all_projects, todo_ids=v2.get("todo_ids") or [])  # drift: what/where/what-to-do
                _cg.remember(session, _spec_id_for_gate, _contract_verdict_box, contracts=_ct_contracts, todo_diffs=_ct_todo_diffs, todo_projects=_ct_todo_projects)  # latest verdict + merge order for the merge webhook
                _fc.register_verified_contracts(   # AFTER the audits: no ghost grounds the next spec
                    spec_id=_spec_id_for_gate, tenant_id=_ct_tenant, workspace_id=_ct_ws,
                    ct_result=_ct_result, contracts=_ct_contracts, catches=_xspec_catches)
                await __import__("v2.orchestration.final_no_wait", fromlist=["_"]).bounded("contract_status", _publish_contract_statuses(
                    milestones_per_project=milestones_per_project,
                    all_projects=all_projects,
                    enforce_result=_xspec_enforce,
                    audit_catches=_xspec_catches,
                    spec_id=_spec_id_for_gate,
                    finalize_diverged=(not _ct_result.ok), session=session,
                    finalize_reason=("" if _ct_result.ok else (_ct_result.error_message or "")),
                ), spec_id=_spec_id_for_gate, tenant_id=str(session.get("tenant_id") or ""))   # final-no-wait
                # ── Contract-Engine receipt (2026-07-05 observability) ──────
                # ONE queryable event per finalize: which contract mechanisms
                # acted (treaty catch / diff-vs-diff net / endpoint reconcile /
                # registry write). Closes the "can't measure the engine" gap —
                # the admin spec-detail reads these back per spec. Best-effort.
                if _spec_id_for_gate:
                    try:
                        from observability import (  # noqa: PLC0415
                            pipeline_events as _cpe,
                        )
                        _dm = _ct_result.dto_mismatches or []
                        _xr = list((locals().get("_xspec_enforce") or {}).get("residual", []) or [])
                        _cpe.record_contract(
                            stage="finalize",
                            spec_id=_spec_id_for_gate,
                            tenant_id=((session.get("tenant_id") or "")
                                       if isinstance(session, dict) else ""),
                            session_id=(session.get("id")
                                        if isinstance(session, dict) else None),
                            ok=_fc.receipt_ok(_contract_verdict_box),
                            detail={
                                "contracts_checked": len(
                                    _ct_result.contract_ids_checked or []),
                                "treaty_catches": [
                                    {"contract_id": m.get("contract_id"),
                                     "consumer_only": m.get("consumer_only")}
                                    for m in _dm
                                    if m.get("source") == "contract_treaty"],
                                "dto_net_catches": [
                                    {"contract_id": m.get("contract_id"),
                                     "consumer_only": m.get("consumer_only")}
                                    for m in _dm
                                    if m.get("source") == "diff_vs_diff"],
                                "reconciled": [
                                    r.get("contract_id")
                                    for r in (_ct_result.reconciled or [])],
                                "registry_recorded": locals().get("_reg_n", 0),
                                "relocks": [f"{r.get('contract_id')}:{r.get('status')}" for r in _ct_result.relocks],
                                # Cross-spec consumer audit (ghost / drift).
                                # `xspec_checked` proves the audit RAN even
                                # when there are 0 catches; a spec like
                                # spec_9b1888 now shows a non-zero count where
                                # the intra-spec `contracts_checked` was 0.
                                "xspec_checked": locals().get(
                                    "_xspec_checked", 0),
                                "xspec_catches": locals().get(
                                    "_xspec_catches", []),
                                # STEP C enforce-repair outcome: how many
                                # drifted parties were re-executed to conform,
                                # whether the treaty holds now, and any residual
                                # (the honest-note case). Proves the guarantee
                                # ran and whether it self-healed.
                                "xspec_enforce_repaired": (
                                    locals().get("_xspec_enforce") or {}
                                ).get("repaired", []),
                                "xspec_enforce_resolved": (
                                    locals().get("_xspec_enforce") or {}
                                ).get("resolved", True),
                                "xspec_enforce_residual": len(_xr),
                                "xspec_enforce_residual_detail": xspec_residual_detail(_xr),
                                **_rc.finalize_fields(_contract_verdict_box, _ct_contracts, _spec_id_for_gate),  # P5.4 receipts
                            },
                        )
                    except Exception as _rce:  # noqa: BLE001
                        print(
                            f"[pipeline-v2] contract receipt emit failed "
                            f"(non-fatal): {type(_rce).__name__}",
                            flush=True,
                        )
                # ── Stage 2 (2026-06-12): make the shadow verdict QUERYABLE.
                # The verifier's AST adapters are running on live diffs for
                # the first time — false positives are a real risk. Logging
                # each verdict to llm_decisions makes the false-positive rate
                # a single SQL query, so strict can be armed on evidence
                # rather than blind. Telemetry-only; never blocks finalize. ──
                try:
                    from db import log_llm_decision as _ct_log  # noqa: PLC0415
                    # Shadow-evidence fields (2026-06-13): so the eventual
                    # strict-mode flip can be armed on data — how many
                    # contracts existed, which were code-derived (the
                    # shared_dto floor) vs model-emitted, and whether the
                    # spec was multi-project. A false positive traced to a
                    # derived id means tighten derivation; to a model id
                    # means tighten the model path.
                    _ct_derived_ids = [
                        (c.get("id") if isinstance(c, dict) else "")
                        for c in _ct_contracts
                        if isinstance(c, dict)
                        and str(c.get("type") or "") == "shared_dto"
                        and str(c.get("id") or "").startswith("derived_link_")
                    ]
                    _ct_party_pids: set = set()
                    for _c in _ct_contracts:
                        if not isinstance(_c, dict):
                            continue
                        _prod = (_c.get("producer") or {})
                        if _prod.get("project_id"):
                            _ct_party_pids.add(_prod["project_id"])
                        for _cons in (_c.get("consumers") or []):
                            if isinstance(_cons, dict) and _cons.get("project_id"):
                                _ct_party_pids.add(_cons["project_id"])
                    _ct_log(
                        kind="contract_finalize_shadow",
                        task_type="validation",
                        model="deterministic",
                        decision={
                            "ok": bool(_ct_result.ok),
                            "enforce_mode": _ct_result.enforce_mode,
                            "contract_ids_checked": list(
                                _ct_result.contract_ids_checked or []
                            ),
                            "verdicts": list(_ct_result.verdicts or [])[:40],
                            "error_message": (_ct_result.error_message or "")[:500],
                            "contracts_total": len(_ct_contracts),
                            "derived_ids": _ct_derived_ids,
                            "multi_project": len(_ct_party_pids) > 1,
                        },
                        session_id=sid,
                        tenant_id=(session.get("tenant_id") or ""),
                        error=("" if _ct_result.ok else "contract_divergence"),
                    )
                except Exception as _ct_log_err:  # noqa: BLE001
                    print(
                        f"[pipeline-v2] finalize verdict log failed "
                        f"(non-fatal): {type(_ct_log_err).__name__}",
                        flush=True,
                    )
                if not _ct_result.ok:
                    # I1 (structural, 2026-06-28): the contract gate NEVER
                    # blocks finalize. Blocking = failing the task = forbidden
                    # — and the old strict early-`return` was the WORST kind:
                    # it refused every PR AND dead-ended the spec in
                    # EXECUTING_PARALLEL limbo (no terminal state → zombie
                    # sweep). A divergence is INTERNAL: it's recorded for the
                    # operator (log_llm_decision above), self-heals via the
                    # finalize reconcile (contract → producer's built route)
                    # and the P3 consumer-realign, and we ALWAYS open the PRs.
                    # The customer is never shown a contract error.
                    print(
                        f"[pipeline-v2] finalize contract divergence "
                        f"(mode={_ct_result.enforce_mode}, NON-BLOCKING per "
                        f"I1): {_ct_result.error_message[:200]}",
                        flush=True,
                    )
        except Exception as _ct_err:  # noqa: BLE001
            print(
                f"[pipeline-v2] finalize contract verifier crashed "
                f"(non-fatal): {type(_ct_err).__name__}: "
                f"{str(_ct_err)[:200]}",
                flush=True,
            )

        if last_per_project:
            print(
                f"[pipeline-v2] finalize: parallel preflight+push+PR "
                f"across {len(last_per_project)} project(s) sid={sid[:12]}",
                flush=True,
            )
            # Tell the customer the code is done and a build check is
            # starting — the build runs on CodeBuild and can take a few
            # minutes; this fills the silent gap before the final
            # summary. (The matching "build check passed" message fires
            # per project inside _finalize_one_project.)
            if not _todo_reactions_enabled():
                await _safe_send(wa_send, phone, _progress.say(session, "final_build"),
                                 channel, chat_id)
            # 2026-09-30 (OOM-wedge fix): each _finalize_one_project runs
            # a CodeBuild build check + push + PR — a HEAVY branch. Cap /
            # serialize the fan-out under memory pressure via the
            # governor; fail open on timeout / when OFF.
            from v2.parallel_governor import MemoryGovernor  # noqa: PLC0415

            _fin_gov = MemoryGovernor(
                cap=len(last_per_project), name="finalize")

            async def _finalize_governed(_pid, _last_ms):
                async with _fin_gov.admit():
                    return await _finalize_one_project(_pid, _last_ms)

            _project_tasks = [
                _finalize_governed(_pid, _last_ms)
                for _pid, _last_ms in last_per_project.items()
            ]
            _project_results = await asyncio.gather(
                *_project_tasks, return_exceptions=True,
            )
            _ct.attribute_branch_prs(all_ms_results, _sp.update_milestone_status)  # also a RESUMED finalize (S-CPHC1Y)
            # Surface any raw-exception siblings (the per-project
            # function catches its OWN expected failures via
            # _annotate_finalize_failure; this catches programming
            # errors, OOMs, asyncio cancellation, etc.). Match the
            # original sequential behavior: log + continue, don't
            # crash the whole finalize.
            for _pid_idx, _res in enumerate(_project_results):
                if isinstance(_res, BaseException):
                    _pid_for_err = list(last_per_project.keys())[_pid_idx]
                    _err_ms = last_per_project[_pid_for_err]
                    _annotate_finalize_failure(
                        last_ms=_err_ms,
                        stage="finalize_one_project_crashed",
                        reason=f"{type(_res).__name__}: {str(_res)[:200]}",
                        project_id=_pid_for_err,
                        branch=(_err_ms.get("branch") or "").strip(),
                    )
                    print(
                        f"[pipeline-v2] finalize_one_project crashed "
                        f"project={_pid_for_err[:14]} sid={sid[:12]}: "
                        f"{type(_res).__name__}: {_res}",
                        flush=True,
                    )
            await __import__("v2.orchestration.final_no_wait", fromlist=["_"]).send_early(spec_id=_spec_id_for_gate, session=session, results=all_ms_results, send=lambda m: _safe_send(wa_send, phone, m, channel, chat_id), phone=phone, channel=channel, chat_id=chat_id)   # code done + PRs open → the short final NOW
    # Persist annotated completed_todos back to session.data BEFORE
    # rendering the summary. Without this, push/preflight/pr_open
    # failures (mutated via _annotate_finalize_failure) live only in
    # the in-memory v2 dict and the admin panel sees empty errors after
    # the container recycles. The same v2 dict is reused below for the
    # renderer + session_manager.update.
    try:
        _v2_persist(sid, v2, session)
    except Exception as _persist_err:
        print(
            f"[pipeline-v2] finalize persist failed sid={sid[:12]}: "
            f"{_persist_err}",
            flush=True,
        )

    # ── REPRODUCE+VERIFY gate (2026-07-09 coupon-incident root fix) ──
    # For a bug-fix spec, PROVE the fix actually resolves the diagnosed
    # failure with a symptom-anchored red→green test BEFORE we let the
    # terminal state be a clean `completed`. Not-confirmed → bounded
    # internal repair/escalation (I3), then an honest non-clean state if
    # still unproven (NEVER a customer hard-reject, I1). Flag-gated behind
    # reproduce-verify (off default → this returns None → no change).
    _reproduce_gate = None
    try:
        _reproduce_gate = await __import__("v2.orchestration.final_no_wait", fromlist=["_"]).bounded("reproduce", _run_reproduce_verify_gate(
            session=session, spec=None, all_ms_results=all_ms_results,
            wa_send=wa_send, sid=sid,
        ), tenant_id=str(session.get("tenant_id") or ""))   # final-no-wait
    except Exception as _rv_err:  # noqa: BLE001 — gate must never freeze finalize
        print(f"[reproduce_verify] gate crashed (non-fatal) "
              f"sid={sid[:12]}: {type(_rv_err).__name__}: {_rv_err}", flush=True)
        _reproduce_gate = None

    # Drain deferred checkouts now the gate has probed them. First let this spec's
    # in-flight red→green probes finish reading the live checkout before deletion.
    await __import__("v2.orchestration.final_no_wait", fromlist=["_"]).bounded("redgreen_drain", _rgd.drain(_REDGREEN_TASKS, _spec_id_for_gate), tenant_id=str(session.get("tenant_id") or ""))   # final-no-wait
    for _defer_spec, _defer_pid in _deferred_ws_cleanup:
        await asyncio.to_thread(_ws_pool.cleanup_workspace, _defer_spec, _defer_pid)

    # ── P4: deferred POST-DEPLOY live-verify receipt ─────────────────
    # A bug-fix spec that shipped a PR and carries a live symptom baseline
    # (P3) can't be live-verified NOW — the customer hasn't deployed. Stash
    # a pending receipt so the recovery sweep re-probes the symptom after a
    # grace window and catches a "fix" that changed nothing live (the SCORM
    # class). No-op unless live-verify is on; never blocks finalize.
    try:
        from v2.live_verify_sweep import (  # noqa: PLC0415
            _RECEIPT_KEY,
            build_pending_receipt,
        )
        _lv_rc = build_pending_receipt(
            session=session, all_ms_results=all_ms_results,
            finalized_ts=time.time())
        if _lv_rc is not None:
            from . import session_manager as _sm_lv  # noqa: PLC0415
            _sm_lv.update(sid, data={_RECEIPT_KEY: _lv_rc})
            _v2_log().info("live_verify.receipt_stored", sid=sid[:12],
                           prs=len(_lv_rc["pr_urls"]))
    except Exception as _lv_err:  # noqa: BLE001 — never block finalize
        _v2_log().debug("live_verify.receipt_persist_skipped", sid=sid[:12],
                        error=type(_lv_err).__name__)

    # Empty-completion guard (2026-08-11): record projects marked done that
    # shipped nothing to the failure ledger, so the false-"completed" class is
    # MEASURED in /api/ops/self-backlog (owner=finalize). The summary surfaces it
    # to the customer; this makes it a Squad-fix signal. Best-effort.
    try:
        from v2 import empty_completion_guard as _ecg  # noqa: PLC0415
        _ecg_hits = _ecg.scan(all_ms_results)
        from v2 import jev as _jev  # noqa: PLC0415
        if _jev.enforce_enabled():
            # Jev CORRECTS the failure-ledger findings (drops confident false
            # positives, adds confident missed gaps). Only ledger ACCURACY
            # changes here — the spec's own output is untouched.
            _ecg_hits = _jev.reconcile_empty_completion(
                all_ms_results, _ecg_hits, spec_id=_spec_id_for_gate)
        else:
            _jev.shadow_empty_completion(all_ms_results, _ecg_hits, spec_id=_spec_id_for_gate)
        if _ecg_hits:
            from observability import pipeline_events as _ecg_pe  # noqa: PLC0415
            # Split disk-verified no-ops (suspect_no_change_verified — the
            # GATE-3/no_change_evidence exemption) into a SEPARATE cause so
            # the verified share stays a visible Goodhart canary in the
            # self-backlog instead of silently vanishing from
            # empty_completion. A mix still emits empty_completion for the
            # real classes.
            _ecg_real = [h for h in _ecg_hits
                         if h.get("class") != "suspect_no_change_verified"]
            _ecg_ver = [h for h in _ecg_hits
                        if h.get("class") == "suspect_no_change_verified"]
            if _ecg_real:
                _ecg_pe.record(
                    kind="failure_cause", ok=False,
                    spec_id=_spec_id_for_gate or None,
                    tenant_id=(session.get("tenant_id") or None),
                    stage="finalize",
                    detail={"cause": "empty_completion",
                            "projects": [h.get("project") for h in _ecg_real][:5],
                            "classes": [h.get("class") for h in _ecg_real][:5]})
            if _ecg_ver:
                _ecg_pe.record(
                    kind="failure_cause", ok=False,
                    spec_id=_spec_id_for_gate or None,
                    tenant_id=(session.get("tenant_id") or None),
                    stage="finalize",
                    detail={"cause": "empty_completion_verified",
                            "projects": [h.get("project") for h in _ecg_ver][:5],
                            "classes": [h.get("class") for h in _ecg_ver][:5]})
    except Exception as _ecg_e:  # noqa: BLE001
        _v2_log().debug("empty_completion emit skipped: %s", type(_ecg_e).__name__)

    # Schema-migration guard emit — same measured-loop as empty_completion.
    try:
        _agg: dict = {}
        for _r in all_ms_results:
            _d = _r.get("diff_per_file") if isinstance(_r, dict) else None
            if isinstance(_d, dict):
                _agg.update(_d)
        from v2 import schema_migration_guard as _smg2  # noqa: PLC0415
        _smg_hits = _smg2.scan(_agg)
        if _smg_hits:
            from observability import pipeline_events as _smg_pe  # noqa: PLC0415
            _smg_pe.record(
                kind="failure_cause", ok=False,
                spec_id=_spec_id_for_gate or None,
                tenant_id=(session.get("tenant_id") or None),
                stage="finalize",
                detail={"cause": "schema_no_migration",
                        "files": [h.get("file") for h in _smg_hits][:5]})
    except Exception as _smg_e:  # noqa: BLE001
        _v2_log().debug("schema_migration emit skipped: %s", type(_smg_e).__name__)

    # ── 2026-05-16 incident fix: honest end-state ────────────────────
    # State from the DISTINCT PR count (spec_946ce13: 'completed' with 0 PRs): >=1 PR & no
    # failures → completed (and only if the SUCCESS GATE below finds build/CI evidence),
    # some failures → partial_success, 0 PRs → failed. Distinct URLs: same-project
    # milestones coalesce into ONE PR. Computed BEFORE the summary (honest header).
    #
    # ── FIX A durable-PR safety net (2026-09-30) ─────────────────────
    # A spec that OPENED a PR must ALWAYS surface it — even when it later
    # FAILS. spec_fb6330dad6f04071 opened Example-Academy/b2bService#35,
    # recorded on the spec row, then 3/11 todos hit planner_blocked and it
    # ended `failed`; the customer was never told the PR existed because the
    # summary's PR links flow only from surviving per-milestone rows and the
    # PR's project had none. Pull EVERY durably-known PR (specs.pr_url +
    # every milestones.pr_url for this spec) and ensure each surfaces in
    # all_ms_results BEFORE the counts/header/blocks are computed — so a
    # partial/failed spec reports "✅ Built & opened PR(s) … ⚠️ Couldn't
    # finish …" instead of a bare "failed" that buries the PR.
    try:
        from v2.orchestration import finalize_pr_surface as _fps  # noqa: PLC0415
        from v2.spec import (  # noqa: PLC0415
            get_spec as _fps_get_spec,
        )
        from v2.spec import (
            list_milestones_for_spec as _fps_lmfs,
        )
        _fps_spec_id = _resolve_spec_id_for_pool(session) or v2.get("spec_id") or ""
        if _fps_spec_id:
            _fps_prs = _fps.collect_durable_prs(
                _fps_spec_id,
                get_spec=_fps_get_spec,
                list_milestones_for_spec=_fps_lmfs,
            )
            _fps_n = _fps.surface_durable_prs(
                all_ms_results, _fps_prs,
                projects_json=_sp._load_projects_json("projects") or {},
            )
            if _fps_n:
                _v2_log().info("finalize.durable_pr_surfaced",
                               spec_id=_fps_spec_id[:16], count=_fps_n)
    except Exception as _fps_err:  # noqa: BLE001
        _v2_log().debug("finalize.durable_pr_surface_skipped",
                        error=type(_fps_err).__name__)

    _manual_block = _manual.annotate_final(v2, all_ms_results, session=session)
    _n_pr = len({
        (r.get("pr_url") or "").strip()
        for r in all_ms_results
        if (r.get("pr_url") or "").strip()
    })
    _sg_verdict, _sg_hold = await __import__("v2.orchestration.final_no_wait", fromlist=["_"]).bounded("success_gate", _sgate.finalize_hold(  # SUCCESS GATE: no ✅ without build/CI evidence
        n_pr=_n_pr, spec_id=(_resolve_spec_id_for_pool(session) or v2.get("spec_id") or ""),
        ms_results=all_ms_results, lang=_session_reply_lang(session), phone=phone, channel=channel, chat_id=chat_id), default=(None, False), tenant_id=str(session.get("tenant_id") or ""))   # final-no-wait
    try:  # Phase 8: the NEXT attempt at this request reads these PR files (prior_attempts)
        from v2 import prior_attempts as _pa_fin  # noqa: PLC0415
        _pa_fin.record_attempt_summary(_resolve_spec_id_for_pool(session) or v2.get("spec_id") or "",
                                       all_ms_results)
    except Exception as _pa_fin_err:  # noqa: BLE001
        _v2_log().debug("finalize.attempt_summary_skipped", error=type(_pa_fin_err).__name__)
    # Ping a human reviewer (project reviewer, else super-admin) with the PR when a
    # non-technical requester's spec opened one — nobody was being told (2026-10-12).
    if _n_pr > 0:
        try:
            from v2.orchestration import pr_ready_early as _pre  # noqa: PLC0415 — PRs announced at creation: no repeat
            await _pre.finalize_notify(
                session=session, spec_id=(_resolve_spec_id_for_pool(session) or v2.get("spec_id") or ""),
                ms_rows=all_ms_results,
                projects=_sp._load_projects_json("projects") or {},
                build_gate=_sg_verdict,
            )
        except Exception as _prn_err:  # noqa: BLE001 — never break finalize
            _v2_log().debug("finalize.pr_review_notify_skipped", error=type(_prn_err).__name__)
    _n_fail = sum(
        1 for r in all_ms_results
        if (r.get("ok") is False) and not r.get("no_changes") and not r.get("manual_step")
    )
    _all_clean = all(r.get("ok") is not False for r in all_ms_results)

    # 2026-09-11 (spec_d489ce): a `completed_unverified` spec — reproduce+verify
    # applied but could NOT prove the fix — was rendered to the customer with the
    # SAME "✅ Done" header as a clean success (the ⚠️ arrived only as a trailing
    # afterthought). Compute the unverified verdict HERE (same signal the state
    # downgrade below uses) and hand it to the summary so its header is honest.
    _will_be_unverified = bool(
        _reproduce_gate
        and _reproduce_gate.get("apply")
        and _reproduce_gate.get("gated_unverified")
        and _n_pr >= 1
    )

    # 2026-09-28 (founder invariant — only the customer or the zombie sweep ends a
    # task): if any milestone is PARKED awaiting the customer's answer, this spec is
    # NOT finished — it is WAITING. Do NOT send a "final summary" or write a terminal
    # state (`failed`/`partial_success`): that killed d322 + orphaned the price-ids
    # answer, so the reply spawned a fresh spec that re-discovered onto the WRONG
    # project. Leave the session in its awaiting state; the answer resumes THIS spec.
    from v2.orchestration import planner_park as _pp_fin  # noqa: PLC0415
    if _pp_fin.parked_session_state(sid) or any(
            (r or {}).get("awaiting_user_input") for r in (all_ms_results or [])):
        _v2_log().info("pipeline_v2.finalize_skipped_parked_awaiting_customer",
                       session_id=sid[:14])
        return

    # Hand to the legacy formatter — it already groups by pr_url and renders per-PR blocks.
    msg = _sp._format_final_summary(all_ms_results, unverified=_will_be_unverified, build_gate=(_sg_verdict if _sg_hold else None), contract_drift=await _dx.prepare_finalize(session, _contract_verdict_box, all_ms_results, v2.get("todo_ids") or [], _spec_id_for_gate))  # drift → ⚠️ steps + notes
    msg = await _dx.localize_card(_ead.add(_manual.insert_before_tail(msg, _manual_block), all_ms_results, session, _spec_id_for_gate), session)  # 🛠 manual steps; card sentences localized once
    msg = _manual.insert_before_tail(msg, await _mplan.finalize(session, _contract_verdict_box, all_ms_results, _resolve_repo_full_and_token, locals().get("all_projects"), gate=_sg_verdict, spec_id=_spec_id_for_gate, lang=_session_reply_lang(session)))  # 🔀 merge + deploy order for >1 PR
    _ct.name_blockers(_sg_verdict, all_ms_results)   # the repair-failed bullet names its step
    from v2.orchestration import (
        result_settle as _rcs,  # noqa: PLC0415 — ONE card, after the checks
    )
    __import__("v2.owner_minimal", fromlist=["_"]).mark_finished(_spec_id_for_gate)  # the work is done — from here only the short final reaches the chat
    _rcs_box = _rcs.open_box(msg, gate=(_sg_verdict if _sg_hold else None), unverified=_will_be_unverified, critic=_onecard.critic_pending(session, v2), lang=_session_reply_lang(session), results=all_ms_results, n_pr=_n_pr, tenant_id=str(session.get("tenant_id") or ""))
    if _rcs_box is None and not await __import__("v2.owner_minimal", fromlist=["_"]).finalize_without_box(msg, session, all_ms_results, _spec_id_for_gate, lambda m: _safe_send(wa_send, phone, m, channel, chat_id)):  # short final, card → PR
        await _safe_send(wa_send, phone, await _ct.finish(_onecard.build(msg, gate=(_sg_verdict if _sg_hold else None), unverified=_will_be_unverified, critic=_onecard.critic_pending(session, v2), lang=_session_reply_lang(session)), session), channel, chat_id)  # ONE card; leftover slots localized
        await _sgate.send_hold_card(_sg_verdict if _sg_hold else _sgate.end_only(_sg_verdict), _session_reply_lang(session), lambda m: _safe_send(wa_send, phone, m, channel, chat_id))  # ⚠️ why
    # Any project blocked on the empty-repo "no base branch" condition, OR on the
    # all-out-of-scope CI/CD/deploy-artifact condition?
    # Detected from the flags _mark_finalize_pr_blocked_no_base /
    # _mark_finalize_pr_blocked_deploy_scope stamped on all_ms_results (robust to the
    # nested _finalize_one_project scope — no nonlocal plumbing).
    from v2.orchestration.deploy_scope_notice import MARKER as _DS_MARKER  # noqa: PLC0415
    _no_base_blocked = any(
        (r or {}).get("finalize_pr_blocked_no_base") for r in (all_ms_results or [])
    )
    _deploy_scope_blocked = any(
        (r or {}).get(_DS_MARKER) for r in (all_ms_results or [])
    )
    if _no_base_blocked or _deploy_scope_blocked:
        # no_base: work was delivered to a branch but the PR surface is blocked on the
        # customer's repo having no base branch (empty/new repo). deploy_scope: every
        # planned file was a CI/CD/deploy/infra artifact SquadCode intentionally strips
        # (nothing left to open a PR for — out of scope, not a failure). Both are honest
        # terminal: partial_success — NEVER the "already in place" no_changes lie, never
        # clean completed, never "failed", even in a mixed multi-project spec where
        # siblings opened PRs. The actionable notice was already sent by the respective
        # _mark_finalize_pr_blocked_* helper.
        _final_state = _sp.STATE_COMPLETED
        _spec_final_state = "partial_success"
    elif _n_pr == 0 and _n_fail == 0 and _all_clean and all_ms_results:
        # Every milestone concluded and NONE failed, yet nothing shipped —
        # the request was ALREADY satisfied (all no-change). Stamping this
        # 'failed' lies in the other direction (2026-07-02 spec_447d1987:
        # Apple/Google Pay was already enabled; customer was told the task
        # failed). Honest terminal state + honest customer line below.
        _final_state = _sp.STATE_COMPLETED
        _spec_final_state = "no_changes_needed"
        try:
            await _safe_send(
                wa_send, phone,
                "ℹ️ Checked your request — what you asked for is already "
                "in place, so no code changes were needed.\n"
                "ℹ️ انراجع طلبك — المطلوب موجود ومفعّل أصلاً، فما احتاج "
                "أي تعديل بالكود.",
                channel, chat_id,
            )
        except Exception:
            pass
    elif _n_pr == 0 and _manual_block and _manual.only_manual_failures(all_ms_results):
        _final_state, _spec_final_state = _sp.STATE_COMPLETED, "no_changes_needed"  # outcome=completed_manual
    elif _n_pr == 0:
        _final_state = "failed"
        _spec_final_state = "failed"
    elif _n_fail > 0:
        _final_state = _sp.STATE_COMPLETED  # session state has no partial; spec does
        _spec_final_state = "partial_success"
    else:
        _final_state = _sp.STATE_COMPLETED
        _spec_final_state = "completed"

    # ── REPRODUCE+VERIFY gate override (apply mode only) ─────────────
    # If the gate ran and, after bounded repair/escalation, the bug fix
    # is STILL not proven to resolve the diagnosed failure, we refuse to
    # stamp a clean `completed` and downgrade to `completed_unverified`
    # (an honest non-clean terminal state — NOT a hard reject per I1).
    # A CLEAN `completed`/`partial_success` that WAS verified is left as-is
    # (the verified flag rides the receipt below). `off`/`shadow`/`skip`
    # → _reproduce_gate is None or non-blocking → no change (byte-for-byte).
    _reproduce_verified = None
    if _reproduce_gate is not None:
        try:
            _reproduce_verified = bool(_reproduce_gate.get("verified"))
            # Capture the pre-override state so the CUSTOMER MESSAGE fires on
            # exactly today's condition (byte-identical surface) while only the
            # STATE flip is narrowed below.
            _pre_override_state = _spec_final_state
            # STATE: only a would-be-CLEAN `completed` drops to
            # `completed_unverified`. A `partial_success` (a milestone genuinely
            # FAILED → `_n_fail>0`) is ALREADY the honest lower state — never
            # launder it UP into the completion-shaped `completed_unverified`
            # (that demoted spec_auto_review from a rate-2
            # `false_complete_failed_milestone` to a rate-3 `unverified`, burying
            # the half-done defect in the owner=unknown bucket). Mirrors every
            # sibling honest-state downgrade in finalize, all gated on a still-
            # clean `completed`. See reproduce_unverified_target_state.
            _ru_state = reproduce_unverified_target_state(
                _pre_override_state, _reproduce_gate)
            if _ru_state:
                _spec_final_state = _ru_state
            # MESSAGE: still sent for BOTH completed and partial. For a partial
            # the summary header shows "Partly done" and NEVER consults the
            # unverified flag (spec_pipeline.py:10272-10293), so this ⚠️ is the
            # ONLY surface telling the customer the shipped bug-fix half is
            # unverified; the gate's picked milestone DID ship
            # (_rv_pick_bug_milestone excludes failed milestones), so "applied
            # but unconfirmed" is accurate about that milestone.
            if (_reproduce_gate.get("apply")
                    and _reproduce_gate.get("gated_unverified")
                    and _pre_override_state in ("completed", "partial_success")):
                await _onecard.follow_up(lambda m: _safe_send(wa_send, phone, m, channel, chat_id),  # one language, no «NOT»
                                    "⚠️ " + _onecard.unverified_line(_session_reply_lang(session)))
        except Exception as _rvo_err:  # noqa: BLE001
            print(f"[reproduce_verify] state override skipped (non-fatal) "
                  f"sid={sid[:12]}: {_rvo_err}", flush=True)

    # ── Unjustified-empty downgrade (2026-08-11 line audit, Subsystem 5 #3) ──
    # Terminal state is derived from PR COUNT alone — a project that opened a PR
    # but shipped NO actual change (and made no honest no-change claim) still
    # reads as a clean `completed`. The empty_completion guard already DETECTS
    # this (unjustified_empty) + measures it; make the TERMINAL STATE honest too:
    # downgrade a clean `completed` to `partial_success` so the customer isn't
    # told "done" when a project produced nothing. Runs AFTER the reproduce gate
    # so completed_unverified (bug-fix-specific) keeps precedence; only touches a
    # still-clean `completed`, never upgrades, never touches failed/no_changes.
    # Best-effort — a guard hiccup must never change a healthy terminal state.
    if _spec_final_state == "completed":
        try:
            from v2 import empty_completion_guard as _ecg2  # noqa: PLC0415
            _empty_hits = [
                h for h in (_ecg2.scan(all_ms_results) or [])
                if h.get("class") == "unjustified_empty"
            ]
            if _empty_hits:
                _spec_final_state = "partial_success"
                _ue_projs = ", ".join(
                    str(h.get("project") or "?") for h in _empty_hits[:3])
                await _rcs.notice(_rcs_box, lambda m: _safe_send(wa_send, phone, m, channel, chat_id),
                    "⚠️ Marked partial — one or more projects finished without "
                    f"any actual change ({_ue_projs}). It was flagged instead of "
                    "reporting a clean success.\n"
                    "⚠️ انعلّم ناقص — في مشروع أو أكثر خلص بدون أي تغيير فعلي "
                    f"({_ue_projs})، فما انحسب نجاح كامل.", _session_reply_lang(session))
        except Exception as _ue_err:  # noqa: BLE001
            _v2_log().debug("unjustified_empty downgrade skipped: %s",
                            type(_ue_err).__name__)

    # ── Contract honest-state (spec_d70647e5, 2026-08-14) ──────────────────
    # A cross-project contract PROMISED (frontend↔backend) but NEVER met — the
    # finalize audit caught unbuilt/ghost producers and the bounded enforce-repair
    # could not reconcile them — must NOT read as a clean `completed`. Downgrade to
    # `partial_success` + name the missing endpoints so "مافي التزام بالعقد" (a
    # broken feature shipped as success, spec_d70647e5) can't recur. Gated by
    # contract-honest-state (shadow=observe, strict=apply); only touches a
    # still-clean `completed`; honest terminal, NOT a hard block (the RED PR
    # contract-status already shows the verdict). New module; best-effort.
    if _spec_final_state == "completed":
        try:
            from v2.contracts.finalize_gate import (  # noqa: PLC0415
                contract_downgrade_verdict,
                honest_customer_message,
            )
            _cv = contract_downgrade_verdict(
                enforce_result=locals().get("_xspec_enforce"),
                audit_catches=locals().get("_xspec_catches", []),
                current_spec_state=_spec_final_state,
                tenant_id=(session.get("tenant_id") or "")
                if isinstance(session, dict) else "")
            # Telemetry so shadow is MEASURABLE (measure→flip): one line per spec
            # that WOULD downgrade — the only signal to justify flipping strict.
            if _cv.get("unbuilt"):
                _v2_log().info(
                    "contract_honest_state spec=%s mode=%s would_downgrade=%s "
                    "unbuilt=%s", (sid or "?")[:14], _cv.get("mode"),
                    bool(_cv.get("downgrade")), _cv.get("unbuilt"))
            if _cv.get("downgrade"):
                _spec_final_state = _cv["new_state"]
                await _safe_send(
                    wa_send, phone,
                    honest_customer_message(_cv.get("unbuilt") or [],
                                            items=_cv.get("items")),
                    channel, chat_id)
        except Exception as _cg_err:  # noqa: BLE001
            _v2_log().debug("contract honest-state skipped: %s",
                            type(_cg_err).__name__)

    # ── Acceptance-criteria enforce (2026-08-11 line audit, Subsystem 5 #4) ──
    # Port of the v1 acceptance enforce to v2: the per-todo acceptance verdicts
    # are now PERSISTED (see _shadow_acceptance). When the acceptance gate is on,
    # a still-clean `completed` spec whose DESIGN acceptance criteria are UNMET
    # downgrades to `partial_success` (fix-before-flip: feature-acceptance-gate
    # default OFF → no-op). Only downgrades a clean `completed`; best-effort.
    if _spec_final_state == "completed":
        try:
            _acc_spec_id = str(
                (session.get("data") or {}).get("spec_id")
                or v2.get("spec_id") or "").strip()
        except Exception as _acc_err:  # noqa: BLE001
            _v2_log().debug("acceptance downgrade skipped: %s",
                            type(_acc_err).__name__)

    # ── Honest-completion gate (2026-09-30, spec_3a0569) ─────────────────────
    # The deepest false-complete class: a spec reads `completed` while (Piece 1)
    # a REAL acceptance criterion had NO work item planned — the PR checklist
    # literally rendered "no work item was planned for this" — or (Piece 2) a
    # milestone shipped a high-confidence NO-OP stub (log + return Task.Completed
    # Task, zero DB write) for a criterion that requires a real effect. Neither
    # net above catches these: the acceptance gate only reads per-todo verdicts +
    # only ever downgrades to partial, and `no_files_changed` can't fire on a stub
    # that DID touch a file. Convert a high-confidence hit into an HONEST FAILURE
    # (Piece 1, near-zero FP) / partial_success (Piece 2, effect-stub) with a
    # customer-readable cause naming the unmet criterion. Flag-gated
    # honest-completion-gate (off|shadow|apply, default apply, SCOPED to
    # critical paths for the stub arm). Fail-open: any error → no change. Only
    # touches a still-clean `completed` (never upgrades / never flips failed).
    if _spec_final_state == "completed":
        try:
            from v2.orchestration import honest_completion_gate as _hcg  # noqa: PLC0415,E501
            _hc_spec_id = str(
                (session.get("data") or {}).get("spec_id")
                or v2.get("spec_id") or "").strip()
            _req_text = str(
                (session.get("data") or {}).get("request")
                or (session.get("data") or {}).get("original_request") or "")
            _hc = _hcg.decide_for_spec(_hc_spec_id, request_text=_req_text)
            # Telemetry so shadow is MEASURABLE (measure→widen): one line per spec
            # that WOULD/DID block, with the reasons.
            if _hc.get("reasons"):
                _v2_log().info(
                    "honest_completion spec=%s mode=%s block=%s reasons=%s",
                    (_hc_spec_id or "?")[:14], _hc.get("mode"),
                    bool(_hc.get("block")), ",".join(_hc.get("reasons") or []))
            if _hc.get("block"):
                # ── FALSE `no_work_item` suppression (2026-10-05, prod
                # spec_3028e4a2 / spec_4d0444d3 / spec_701b28bb — all todos
                # completed + a real PR, finalize stamped partial_success). The
                # gate's `unaddressed` signal is derived from the spec-gen
                # acceptance→todo map; when that map was never BUILT (every
                # criterion maps to ZERO todos — the hardener fabricates empty
                # covers for legacy string-shape criteria) it reads EVERY criterion
                # as `not_planned` and hard-fails a fully-shipped spec. An all-empty
                # map is a tooling gap, not a planning gap — don't let it flip a
                # clean all-completed/≥1-PR terminal state. Diff-grounded stub
                # blockers (Piece 2) + genuine partial gaps are NEVER suppressed.
                _hc_suppress = False
                if (bool(_hc.get("unaddressed")) and not _hc.get("stub_blockers")
                        and _n_fail == 0 and _n_pr >= 1):
                    try:
                        from v2.spec import get_spec as _hc_get_spec  # noqa: PLC0415
                        _hc_spec = _hc_get_spec(_hc_spec_id) or {}
                        _hc_an = (_hc_spec.get("analysis")
                                  if isinstance(_hc_spec.get("analysis"), dict)
                                  else {})
                        _hc_trace_unbuilt = _acceptance_trace_is_unbuilt(
                            _hc_an.get("acceptance_coverage"),
                            _hc_spec.get("acceptance_criteria"))
                        _hc_suppress = _should_suppress_honest_block(
                            _hc, _hc_trace_unbuilt)
                        if _hc_suppress:
                            _v2_log().info(
                                "honest_completion.suppressed_unbuilt_trace "
                                "spec=%s n_criteria=%s n_gaps=%s n_pr=%s",
                                (_hc_spec_id or "?")[:14],
                                len(_hc_spec.get("acceptance_criteria") or []),
                                len(_hc_an.get("acceptance_coverage_gaps") or []),
                                _n_pr)
                    except Exception as _hc_tr_err:  # noqa: BLE001
                        _hc_suppress = False
                        _v2_log().debug(
                            "honest_completion.suppress_probe_skipped spec=%s "
                            "err=%s", (_hc_spec_id or "?")[:14],
                            type(_hc_tr_err).__name__)
                if not _hc_suppress:
                    # Piece 1 (unaddressed criterion) is an HONEST FAIL: the request
                    # was not built. Piece 2 (effect-stub only) is at least a partial.
                    _honest_fail = bool(_hc.get("unaddressed"))
                    _spec_final_state = _hcg.honest_state_from_verdict(
                        _spec_final_state, _hc)
                    if _honest_fail:
                        _final_state = "failed"
                    await _rcs.notice(_rcs_box,
                        lambda m: _safe_send(wa_send, phone, m, channel, chat_id),
                        ("⚠️ Please confirm — " if _honest_fail else "⚠️ Marked partial — ")
                        + _hc.get("cause", "an acceptance criterion needs a check")
                        + ".\n"
                        + ("⚠️ بدها تأكيد — " if _honest_fail else "⚠️ انعلّم ناقص — ")
                        + "في معيار قبول ما إله شغل مخطّط أو انشحن كـ stub بدون "
                        "تأثير فعلي؛ رجع للمراجعة ليتأكد قبل ما ينحسب ناجح.",
                        _session_reply_lang(session))
        except Exception as _hc_err:  # noqa: BLE001
            _v2_log().debug("honest_completion gate skipped: %s",
                            type(_hc_err).__name__)

    # ── Weighted, FALSIFIABLE acceptance score (replica parity.py pattern) ────
    # The `completed_unverified` root is that acceptance criteria are prose that never
    # bind to a number. This turns the per-criterion signals we ALREADY have —
    # coverage_honesty delivery verdict + plan_verifiability tier + an inferred
    # must/should/could weight — into ONE weighted score, SURFACES it to the customer
    # (a quantified acceptance verdict, not vibes), records it on the spec, and — the
    # gap honest_completion MISSES — downgrades a clean `completed` to partial_success
    # when a MUST criterion was DROPPED (covering todos existed but none completed;
    # honest_completion only catches NOT_PLANNED). Conservative + threshold-free (never
    # a tuned cutoff), composes with the honest + critic gates.
    # (on | shadow | off). Best-effort, never raises into finalize.
    try:
        # ONLY a clean `completed` (fable R3: acting on an already-partial/stub spec
        # would stack a contradictory "100% met" on top of its "Marked partial" message).
        if _spec_final_state == "completed":
            _was_sid = (session.get("data") or {}).get("spec_id") or v2.get("spec_id") or ""
            from v2.spec import get_spec as _was_gs  # noqa: PLC0415
            _was_sp = (_was_gs(_was_sid) or {}) if _was_sid else {}
            _was_an0 = _was_sp.get("analysis") if isinstance(_was_sp.get("analysis"), dict) else {}
            # #585 guard (fable R1): the spec-gen hardener fabricates an all-empty
            # coverage map for string-shape criteria → coverage_honesty marks EVERY
            # criterion `not_planned`. honest_completion deliberately SUPPRESSES exactly
            # this unbuilt-trace class (it is NOT a real set of gaps — the work shipped).
            # The scorer must suppress it too, or it re-downgrades a fully-shipped spec
            # and sends a false "0/N (0%)" line. Reuse the SAME helper honest_completion uses.
            _was_unbuilt = False
            if _was_sid:
                try:
                    _was_unbuilt = _acceptance_trace_is_unbuilt(
                        _was_an0.get("acceptance_coverage"), _was_sp.get("acceptance_criteria"))
                except Exception as _ub_err:  # noqa: BLE001
                    _was_unbuilt = True  # fail-CLOSED: can't prove the trace is real → skip the scorer
                    _v2_log().debug("acceptance_score.unbuilt_probe_skipped %s", type(_ub_err).__name__)
            if _was_sid and not _was_unbuilt:
                from v2 import plan_verifiability as _was_pv  # noqa: PLC0415
                from v2.orchestration import coverage_honesty as _was_ch  # noqa: PLC0415
                from v2.orchestration import weighted_acceptance_scorer as _was  # noqa: PLC0415
                _was_report = [r for r in (_was_ch.build_report(_was_sid) or [])
                               if isinstance(r, dict)]
                # Slice 3: grade must/should/could with ONE cheap LLM call (bounded,
                # off-loop). Per criterion, an empty/absent LLM weight ("" — incl. a SOFT
                # LLM failure, parse_weights' design) falls back to keyword infer_weight,
                # so failure degrades EXACTLY to Slice 1. The LLM may re-tier a keyword
                # should/could UP to must (corrects modal-"should" over-match) → a
                # more-accurate honest downgrade on a genuinely-dropped must, never a
                # fabricated one.
                _was_wts = []
                try:
                    from v2 import criterion_weight as _cw  # noqa: PLC0415
                    if _was_report:
                        import asyncio as _cw_aio  # noqa: PLC0415
                        _was_wts = await _cw_aio.wait_for(
                            _cw.classify_weights([r.get("criterion") or "" for r in _was_report],
                                                 _cw.build_brain_call_llm()),
                            timeout=60)
                except Exception as _cw_err:  # noqa: BLE001
                    _was_wts = []
                    _v2_log().debug("acceptance_score.weights_skipped %s", type(_cw_err).__name__)
                _was_items = []
                for _wi, _it in enumerate(_was_report):
                    _ctext = _it.get("criterion") or ""
                    try:
                        _tier = _was_pv.classify(_ctext)
                    except Exception as _tier_err:  # noqa: BLE001
                        _tier = ""
                        _v2_log().debug("acceptance_score.classify_skipped %s",
                                        type(_tier_err).__name__)
                    _wt = _was_wts[_wi] if _wi < len(_was_wts) and _was_wts[_wi] else _was.infer_weight(_ctext)
                    _was_items.append({
                        "criterion": _ctext, "verdict": _it.get("verdict"),
                        "weight": _wt, "verifiability": _tier,
                    })
                _was_score = _was.score_acceptance_matrix(_was_items)
                if _was_score.get("total"):
                    # Slice 2: fold the spec-level red→green PROOF (reuse critic_gate's
                    # pure verdict) into the score + the surfaced line — ACTUAL proof
                    # (ran + passed), stronger than mere checkability. Robust, no
                    # per-todo key-matching. State stays critic_gate's job (below).
                    _was_proof = {}
                    try:
                        from v2.critic_gate import critic_verdict as _was_cv  # noqa: PLC0415
                        _was_proof = _was_cv(_was_an0.get("redgreen")) or {}
                    except Exception as _pf_err:  # noqa: BLE001
                        _v2_log().debug("acceptance_score.proof_skipped %s", type(_pf_err).__name__)
                    _was_score["proof"] = _was_proof
                    _v2_log().info(
                        "acceptance_score spec=%s mode=%s pct=%s tier=%s rec=%s "
                        "delivered=%s/%s must_missing=%s proven=%s contradictory=%s",
                        (_was_sid or "?")[:14], "on", _was_score.get("weighted_pct"),
                        _was_score.get("tier"), _was_score.get("recommendation"),
                        _was_score.get("delivered"), _was_score.get("total"),
                        len(_was_score.get("must_missing") or []),
                        _was_proof.get("proven"), _was_proof.get("contradictory"))
                    try:
                        from v2.spec import update_spec as _was_us  # noqa: PLC0415
                        _was_us(_was_sid, analysis={"acceptance_score": _was_score})  # jsonb-merge
                    except Exception as _was_perr:  # noqa: BLE001
                        _v2_log().debug("acceptance_score persist skipped: %s",
                                        type(_was_perr).__name__)
                    # The SESSION's language (was hard-coded "ar": an English
                    # project got an Arabic acceptance line — sandbox run).
                    _was_line = _was.customer_line(_was_score, _session_reply_lang(session),
                                                   _was_proof)
                    if _was_line:
                        await _rcs.tail_or_send(_rcs_box, lambda m: _safe_send(wa_send, phone, m, channel, chat_id), _was_line)  # in the ONE card
                    # honest hard-rule: a MUST criterion DROPPED → not a clean
                    # completion (the gap honest_completion misses). Only
                    # completed→partial_success; never the reverse, never a threshold.
                    if _was_score.get("recommendation") == "downgrade_partial":
                        _spec_final_state = "partial_success"
                        _v2_log().info("acceptance_score.downgraded_partial spec=%s",
                                       (_was_sid or "?")[:14])
                    elif _was_score.get("recommendation") == "unverified":  # success gate 10-29
                        _spec_final_state = "completed_unverified"
    except Exception as _was_err:  # noqa: BLE001
        _v2_log().debug("acceptance_score skipped: %s", type(_was_err).__name__)

    # ── Independent-critic downgrade (plan↔verify, S3) ───────────────────────
    # LAST in the chain: a spec that survived every gate as a clean `completed` but
    # has NO proven RED→GREEN still reads as done (S1 shadow: ~100%). The critic
    # reads the probe's proof and, in `on` mode, downgrades it → completed_unverified.
    # Default `shadow` → log-only, zero behaviour change (measure→flip). Best-effort.
    if _spec_final_state == "completed":
        try:
            from v2 import critic_gate as _crg  # noqa: PLC0415
            _crg_dec = _crg.finalize_decision(
                spec_id=((session.get("data") or {}).get("spec_id") or v2.get("spec_id") or ""),
                current_state=_spec_final_state)
            if _crg_dec.get("would_downgrade"):
                _v2_log().info("critic.finalize", mode=_crg_dec.get("mode"),
                               would_downgrade=True, applied=_crg_dec.get("applied"),
                               critic=_crg_dec.get("critic_verdict"), spec=(sid or "")[:14])
            if _crg_dec.get("applied"):
                _spec_final_state = _crg_dec["new_state"]
                await _onecard.follow_up(lambda m: _safe_send(wa_send, phone, m, channel, chat_id),
                                    "⚠️ " + _onecard.critic_line(_session_reply_lang(session)))
        except Exception as _crg_err:  # noqa: BLE001
            _v2_log().debug("critic finalize downgrade skipped: %s", type(_crg_err).__name__)

    await _rcs.dispatch(_rcs_box, spec_id=_spec_id_for_gate, session=session, send=lambda m: _safe_send(wa_send, phone, m, channel, chat_id), after=lambda: _sgate.send_hold_card(_sg_verdict if _sg_hold else _sgate.end_only(_sg_verdict), _session_reply_lang(session), lambda m: _safe_send(wa_send, phone, m, channel, chat_id)))  # final card now, or ⏳ + the final card after the checks
    _spec_final_state = _sgate.hold_final_state(_spec_final_state, _sg_verdict if _sg_hold else None,
                                                (session.get("data") or {}).get("spec_id") or v2.get("spec_id"))
    from . import session_manager  # noqa: PLC0415
    session_manager.update(sid, state=_final_state)
    # Spec table also gets the truth — admin panel + cost rollup read
    # specs.state directly.
    try:
        _spec_id_for_state = (session.get("data") or {}).get("spec_id") or v2.get("spec_id") or ""
        if _spec_id_for_state:
            from v2.spec import update_spec as _update_spec  # noqa: PLC0415
            _update_spec(_spec_id_for_state, state=_spec_final_state)
            _sgate.recompute_cost(_spec_id_for_state)  # specs.cost_cents_running = the real ledger total
            # Stamp the reproduce-verify receipt on the spec analysis so
            # the admin panel / receipt shows whether the bug fix was
            # PROVEN (source="reproduced") vs shipped unverified.
            if _reproduce_gate is not None:
                try:
                    from v2.spec import get_spec as _get_spec  # noqa: PLC0415
                    _cur_an = (_get_spec(_spec_id_for_state) or {}).get("analysis")
                    _cur_an = _cur_an if isinstance(_cur_an, dict) else {}
                    _rv_receipt = dict(_reproduce_gate.get("receipt") or {})
                    if _reproduce_verified:
                        _rv_receipt["discovery_root_cause_source"] = "reproduced"
                    _update_spec(
                        _spec_id_for_state,
                        analysis={**_cur_an, "reproduce_verify": _rv_receipt},
                    )
                except Exception as _rvr_err:  # noqa: BLE001
                    print(f"[reproduce_verify] receipt persist skipped "
                          f"(non-fatal): {_rvr_err}", flush=True)
            from v2.agents.todo_state_reconcile import reconcile_spec_todo_states as _recon_todos  # noqa: PLC0415
            _recon_todos(_spec_id_for_state)
            # The counter-derived state above can read `failed` (0 PRs) even when
            # the just-reconciled todo rows show real completed work — and the SAME
            # stale 0-PR under-read lands a durably-shipped spec in the
            # `no_changes_needed` arm ("already in place") instead, whenever its
            # milestones also read ok (the residual hole flagged in #584). Trust the
            # milestone-derived rollup + a DB re-read of durable PRs to un-bury that
            # work — promote ONLY failed→partial_success or
            # no_changes_needed→partial_success (never any other transition, never a
            # clean `completed`). Keeps the persisted state honest with its own todos.
            if _spec_final_state in ("failed", "no_changes_needed"):
                from v2.spec import roll_up_spec_state as _rollup  # noqa: PLC0415
                # Re-read durable PRs from the DB (spec + milestone rows) so an
                # all-completed spec whose PR counter under-read to 0 (stale /
                # cross-host all_ms_results) is not buried as `failed` when its
                # work actually shipped — prod spec_084f932. Never raises → 0 on
                # any hiccup, so the pre-existing failed state stands unchanged.
                _durable_pr_n = 0
                _durable_pr_dict: dict = {}
                try:
                    from v2.orchestration import finalize_pr_surface as _fps_rec  # noqa: PLC0415
                    from v2.spec import get_spec as _gs_rec  # noqa: PLC0415
                    from v2.spec import (  # noqa: PLC0415
                        list_milestones_for_spec as _lmfs_rec,
                    )
                    _durable_pr_dict = _fps_rec.collect_durable_prs(
                        _spec_id_for_state, get_spec=_gs_rec,
                        list_milestones_for_spec=_lmfs_rec) or {}
                    _durable_pr_n = len(_durable_pr_dict)
                except Exception as _dpr_err:  # noqa: BLE001
                    _v2_log().debug("finalize.durable_pr_recount_skipped error=%s",
                                    type(_dpr_err).__name__)
                _rollup_state = _rollup(_spec_id_for_state)
                if _spec_final_state == "no_changes_needed":
                    # The DB proves a PR shipped → NOT a no-op; correct the false
                    # "already in place" surface (undelivered_pr_notice below fires
                    # since _n_pr==0 in this arm) and the terminal state.
                    _honest_state = honest_no_changes_state_from_rollup(
                        _spec_final_state, _rollup_state, _durable_pr_n)
                else:
                    _honest_state = honest_failed_state_from_rollup(
                        _spec_final_state, _rollup_state, _durable_pr_n)
                if _honest_state != _spec_final_state:
                    _v2_log().info(
                        "finalize.honest_failed_promotion",
                        spec_id=_spec_id_for_state[:16],
                        was=_spec_final_state, now=_honest_state,
                    )
                    _spec_final_state = _honest_state
                    _update_spec(_spec_id_for_state, state=_spec_final_state)
                    # The SESSION row was persisted as `failed` at the top of
                    # finalize (the same 0-PR under-read), but the spec was just
                    # promoted to a shipped-work state. Reconcile the session to the
                    # partial convention ("session state has no partial; spec does" →
                    # STATE_COMPLETED) so the admin/ops task record + SISA's own
                    # evidence don't show FAILED for work that durably shipped (prod
                    # spec_701b28 PR#203 / spec_4d0444 PR#209). Only on a genuine
                    # failed→partial promotion; the no_changes arm already wrote
                    # STATE_COMPLETED. Best-effort; keep the local in sync for the
                    # terminal print below so the log never diverges from the row.
                    _reconciled_sess = reconciled_session_state_after_promotion(
                        _final_state, _honest_state, _sp.STATE_COMPLETED)
                    if _reconciled_sess != _final_state:
                        try:
                            session_manager.update(sid, state=_reconciled_sess)
                            _final_state = _reconciled_sess
                        except Exception as _sess_rec_err:  # noqa: BLE001
                            _v2_log().debug(
                                "finalize.session_state_reconcile_skipped error=%s",
                                type(_sess_rec_err).__name__)
                    # The customer summary was SENT earlier from the same stale
                    # all_ms_results that under-read the PR count to 0 → it told
                    # them "no pull request was opened" even though the DB proves
                    # one shipped. Correct that false surface now (the stored
                    # state was just fixed above). Only fires when the summary
                    # surfaced zero PRs (_n_pr==0); best-effort so a send hiccup
                    # never unwinds the honest state write.
                    try:
                        _pr_notice = undelivered_pr_notice(
                            _n_pr, list(_durable_pr_dict.keys()))
                        if _pr_notice:
                            _v2_log().info(
                                "finalize.undelivered_pr_notice_sent",
                                spec_id=_spec_id_for_state[:16],
                                urls=len(_durable_pr_dict),
                            )
                            await _safe_send(
                                wa_send, phone, _pr_notice, channel, chat_id)
                    except Exception as _upn_err:  # noqa: BLE001
                        _v2_log().debug(
                            "finalize.undelivered_pr_notice_skipped error=%s",
                            type(_upn_err).__name__)
    except Exception as _us_err:
        print(
            f"[pipeline-v2] update_spec(state={_spec_final_state!r}) "
            f"failed (non-fatal): {_us_err}",
            flush=True,
        )
    print(
        f"[pipeline-v2] finalized sid={sid[:12]} — "
        f"prs={_n_pr} fails={_n_fail} milestones={len(all_ms_results)} "
        f"across {len(completed)} completed todo(s) → "
        f"session={_final_state} spec={_spec_final_state}",
        flush=True,
    )

    # ── Independent SECURITY critic (plan↔verify, Sx-sec) ─────────────────────
    # The MCP-PR incident (2026-10-15): a spec shipped `completed` + PR and read as a
    # SUCCESS, yet a human had to fix cross-company reads, a token in the payload, a
    # silent except, an N+1 and mixed id kinds — the proof critic judges red→green, not
    # SECURITY, so the human was the only gate. This panel (Cloudflare-sharpened
    # adversarial lenses) reviews the ACTUAL shipped diff. On `on` it SURFACES a
    # breach-class finding to the customer so the pipeline — not the founder — is the
    # security gate; it NEVER blocks the spec, downgrades state, or edits customer code
    # (hard customer-account boundary). Runs AFTER the terminal state is persisted — its
    # only LLM round in the finalize tail, bounded by wait_for — so a slow/hung provider
    # can neither stall the state write nor lose it on a crash (fable R5). Best-effort,
    # flag-gated, never raises into finalize.
    try:
        from v2 import critic_security as _crisec  # noqa: PLC0415
        _sec_diff: dict = {}
        for _sr in all_ms_results:
            _sd = _sr.get("diff_per_file") if isinstance(_sr, dict) else None
            if isinstance(_sd, dict):
                _sec_diff.update(_sd)
        _sec_spec_id = (session.get("data") or {}).get("spec_id") or v2.get("spec_id") or ""
        if _sec_diff and _sec_spec_id:
            _sec_diff_summary = "\n".join(
                f"--- {_f}\n{(_t or '')[:2000]}" for _f, _t in list(_sec_diff.items())[:25]
            )
            _sec_criteria = ""
            try:
                from v2.spec import get_spec as _get_spec_sec  # noqa: PLC0415
                _sspec = _get_spec_sec(_sec_spec_id) or {}
                _sec_criteria = "\n".join(
                    str((_c or {}).get("criterion") or _c or "")
                    for _c in (_sspec.get("acceptance_criteria") or [])
                )
            except Exception as _sec_crit_err:  # noqa: BLE001
                _v2_log().debug("critic_security criteria fetch skipped: %s",
                                type(_sec_crit_err).__name__)

            async def _sec_call_llm(system: str, user: str):
                import asyncio  # noqa: PLC0415

                def _run():
                    from claude_runner import _get_litellm_model, model_out_limit  # noqa: PLC0415
                    from v2.brain import _llm_structured_call  # noqa: PLC0415
                    _m, _ = _get_litellm_model("validation")
                    return _llm_structured_call(
                        system_prompt=system, user_prompt=user,
                        task_type="validation", max_tokens=model_out_limit(_m))
                _rr = await asyncio.to_thread(_run)
                return (_rr or {}).get("parsed") or {}

            import asyncio as _sec_aio  # noqa: PLC0415
            _sec_res = await _sec_aio.wait_for(
                _crisec.shadow_security_review(
                    spec_ctx={"spec_id": _sec_spec_id,
                              "criteria": _sec_criteria[:3000],
                              "diff_summary": _sec_diff_summary,
                              "max_diff_chars": 16000},
                    call_llm=_sec_call_llm,
                ),
                timeout=120,
            )
            if _sec_res and _sec_res.get("verdict") == _crisec.REFUTED:
                # Telemetry on EVERY refuted panel (incl. code-quality lenses) so the
                # founder/SISA see them — but under a DEDICATED kind that is invisible
                # to the failure ledger (fable R3: an advisory on a shipped spec is
                # not a spec failure and must not drag SISA toward completed specs).
                try:
                    from observability import pipeline_events as _sec_pe  # noqa: PLC0415
                    _sec_pe.record(
                        kind="security_review", ok=False,
                        spec_id=_sec_spec_id or None,
                        tenant_id=(session.get("tenant_id") or None),
                        stage="finalize",
                        detail={"cause": "security_review_finding",
                                "lens_verdicts": _sec_res.get("lens_verdicts"),
                                "findings": (_sec_res.get("findings") or "")[:300]})
                except Exception as _sec_pe_err:  # noqa: BLE001
                    _v2_log().debug("critic_security event skipped: %s",
                                    type(_sec_pe_err).__name__)
                # Customer surface ONLY on `on` (shadow MEASURES — telemetry above
                # still fires — but never messages the customer; fable 2nd-pass),
                # ONLY breach-class findings, and ONLY when a PR actually shipped
                # (fable R2 — never say "verify before merge" about code that never
                # reached them; _n_pr under-reads conservatively → a missed advisory,
                # never a false one).
                _sec_cust = (_sec_res.get("customer_findings") or "")[:600]
                if _sec_cust and _n_pr >= 1:
                    await _safe_send(
                        wa_send, phone, security_advisory_text(
                            _sec_cust, _session_reply_lang(session)),
                        channel, chat_id)
                await _secnote.maybe_send(_sec_res, session=session, wa_send=wa_send, n_pr=_n_pr, advisory_sent=bool(_sec_cust and _n_pr >= 1))
    except Exception as _sec_err:  # noqa: BLE001
        _v2_log().debug("critic_security panel skipped: %s", type(_sec_err).__name__)

    # Finalize-lock release moved OUT of the body — it now runs in the
    # outer `_finalize_per_todo_pipeline_v2` finally (via
    # `_release_finalize_lock`) so EVERY exit path releases it, not
    # just normal completion. See that function.


# ═════════════════════════════════════════════════════════════════════
# Helpers
# ═════════════════════════════════════════════════════════════════════


def _ms_failure_dict(
    milestone: dict, all_projects: dict, *, error: str,
) -> dict:
    """Build a milestone-level failure result dict in the v2 shape."""
    pid = milestone.get("project_id", "")
    return {
        "ok":           False,
        "milestone_id": milestone.get("id", ""),
        "todo_id":      milestone.get("todo_id", ""),
        "project_id":   pid,
        "project_name": (all_projects.get(pid) or {}).get("name", pid),
        "branch":       "",
        "preview_url":  "",
        "pr_url":       "",
        "files_changed": [],
        "diff_stat":    "",
        "error":        error,
    }


def _propagate_pr_url_to_bundled_siblings(
    *,
    pr_url: str,
    project_id: str,
    branch: str,
    last_ms: dict,
    all_ms_results: list[dict],
    db_update: Callable[..., None] | None = None,
) -> list[str]:
    """Workspace-pool bundles N todos for one project onto ONE branch.
    `_finalize_one_project` opens exactly ONE PR per project and sets
    pr_url on `last_ms` only. Every OTHER milestone that committed on
    the SAME branch is ALSO in that PR (the executor stacked their
    commits onto this branch), but their in-memory record still has
    `pr_url=""`. `_format_final_summary`'s bucketing then routes them
    to the failure-singleton path:

        if r.get("ok") and pr_url: → pr_groups
        else:                       → singletons → ❌ <project> — failed

    spec S-DVBS9E (2026-05-24): customer saw "⚠️ Partly done" + a
    phantom ❌ failure line for the default-tab todo whose code DID
    ship in PR #74. Both todos succeeded, both committed to branch
    `squadcode/20260523-211907-fxze`, one PR opened against that
    branch — but only the last todo's milestone got attributed to it.

    Fix: attribute the PR to every bundled sibling — in-memory (so
    the renderer buckets correctly) AND in the milestones DB row (so
    admin panel + dashboards aren't lying either).

    Skip:
      - the `last_ms` itself (caller already attributed it)
      - milestones for a different project
      - milestones on a different branch (genuinely separate work)
      - milestones with ok=False (real failures — don't relabel them)
      - milestones that already have a pr_url (idempotent)

    Billing is intentionally NOT re-fired here. One PR = one billing
    event, fired against `last_ms` by the caller (feedback_billing_per_pr).

    Returns the list of milestone_ids attributed to this PR.
    """
    attributed: list[str] = []
    for sibling in all_ms_results:
        if sibling is last_ms:
            continue
        if (sibling.get("project_id") or "") != project_id:
            continue
        if (sibling.get("branch") or "") != branch:
            continue
        if not sibling.get("ok"):
            continue
        if (sibling.get("pr_url") or "").strip():
            continue
        sibling["pr_url"] = pr_url
        mid = (sibling.get("milestone_id") or "").strip()
        if mid and db_update is not None:
            try:
                db_update(
                    mid,
                    status="complete",
                    pr_url=pr_url,
                    pr_branch=branch,
                    commit_sha=sibling.get("commit_sha", "") or "",
                    error="",
                )
            except Exception as _sib_err:  # noqa: BLE001
                print(
                    f"[pipeline-v2] sibling PR-attribution DB write "
                    f"failed mid={mid[:14]}: {_sib_err}",
                    flush=True,
                )
        if mid:
            attributed.append(mid)
    return attributed


def _build_prior_todos_context(completed_todos: list[dict]) -> str:
    """Synthesize a "Previous todos in this spec" block for the analyzer.

    The analyzer reads from the Atlas index (built per-project, not
    per-branch), so it cannot see live commits from prior todos in
    THIS spec. Pass that information as text so the model knows what
    has changed and can reason about it. Empty string when there are
    no completed todos yet (todo 0 case).
    """
    if not completed_todos:
        return ""
    parts = [
        "## Previous todos in this spec (committed code on the branches below)",
        "That code lives ONLY on the listed branches — it is NOT in the atlas "
        "index or the default-branch clone, so searches will not find it. If "
        "this todo CONSUMES it (e.g. a screen calling endpoints another todo "
        "just added), the CONTRACTS block is the interface: bind to it and do "
        "NOT ask the customer for shapes the contract already gives.",
    ]
    for i, t in enumerate(completed_todos, start=1):
        ok = "✅" if t.get("ok") else "❌"
        parts.append(f"\n### Todo {i}: {ok}")
        for ms in t.get("milestones") or []:
            pname = ms.get("project_name") or ms.get("project_id") or "?"
            files = ", ".join((ms.get("files_changed") or [])[:6]) or "(no file list)"
            branch = ms.get("branch") or "(no branch)"
            status = "✅" if ms.get("ok") else f"❌ {(ms.get('error') or '')[:80]}"
            _ds = str(ms.get("diff_stat") or "").strip()
            parts.append(f"- *{pname}*: {status} on `{branch}` — files: {files}"
                         + (f" ({_ds[:200]})" if _ds else ""))
    parts.append("\n(end of previous-todos context)\n")
    return "\n".join(parts)


def _branches_at_end_of_idx(completed_todos: list[dict]) -> dict[str, str]:
    """Compute the branches_per_project tracker at the end of the
    given list of completed todos. Used to revert the tracker when
    the user revises a todo (we want to restart that todo from the
    prior todo's end state, not from this todo's failed attempt).
    """
    branches: dict[str, str] = {}
    for t in completed_todos:
        for ms in t.get("milestones") or []:
            if ms.get("ok") and ms.get("branch"):
                branches[ms["project_id"]] = ms["branch"]
    return branches


def _safe_kickoff_task(
    *, session: dict, spec: dict, idx: int, feedback: str,
    wa_send: Callable, sid: str, label: str,
) -> "asyncio.Task":
    """Schedule `_kickoff_todo_v2` as a fire-and-forget task with a
    done-callback that surfaces unhandled exceptions instead of
    swallowing them.

    ── 2026-05-18 (Phase E: E6) ──
    Pre-fix: `asyncio.create_task(_kickoff_todo_v2(...))` had no
    `add_done_callback`. If the coroutine raised during DB/import/
    network setup, asyncio just logged "Task exception was never
    retrieved" to stderr and the customer's session sat in silence
    until the recovery sweep noticed minutes later. Now: every
    fire-and-forget kickoff routes through here, and a done-callback
    flips session state to 'failed' (best-effort) on unhandled
    exceptions so the customer sees a real outcome.
    """
    from job_queue import durable_hooks as _dqh  # noqa: PLC0415
    _task = asyncio.create_task(_kickoff_todo_v2(  # detached ⇒ never "inside" a job
        session=session, spec=spec, idx=idx, feedback=feedback, wa_send=wa_send,
    ), context=_dqh.detached_context())
    from v2.orchestration import halt_watch as _halt_watch  # noqa: PLC0415
    _halt_watch.register(sid, _task)        # paused/cancelled -> cancelled within seconds

    def _on_done(t: "asyncio.Task") -> None:
        if t.cancelled():
            return
        _exc = t.exception()
        if _exc is None:
            return
        print(
            f"[pipeline-v2] kickoff task ({label}) raised "
            f"{type(_exc).__name__}: {str(_exc)[:300]} — "
            f"flipping sid={sid[:12]} state='failed'",
            flush=True,
        )
        try:
            import db as _db_kdc  # noqa: PLC0415
            with _db_kdc.get_cursor() as _cur_kdc:
                _cur_kdc.execute(
                    "UPDATE v2_sessions SET state='failed', "
                    "updated_at=NOW() WHERE id=%s "
                    "AND state NOT IN ('completed','failed','cancelled','expired')",
                    (sid,),
                )
        except Exception as _flip_err:
            print(
                f"[pipeline-v2] kickoff done-callback state flip failed "
                f"for sid={sid[:12]}: {_flip_err}",
                flush=True,
            )

    _task.add_done_callback(_on_done)
    return _task


def _last_good_sha_at_end_of_idx(completed_todos: list[dict]) -> dict[str, str]:
    """Compute the last_good_sha_per_project map at the end of the
    given completed-todos list.

    ── 2026-05-18 (Phase C: C7) ──
    Pre-fix: `last_good_sha_per_project` was append-only. After a
    revise rebuilt `branches_per_project` back to an earlier todo's
    state, the SHA map still held SHAs from the abandoned later
    todos — on a subsequent failure, `reset_to_sha` would target a
    SHA from a different branch line, moving the new branch tip to
    orphan commits. Now: rebuild the SHA map from completed_todos
    (the same source of truth as `_branches_at_end_of_idx`) so the
    two stay consistent.

    Each successful milestone result carries `branch` + `commit_sha`.
    Walking in order, the last seen `commit_sha` per project_id is
    the head of the kept branch line.
    """
    shas: dict[str, str] = {}
    for t in completed_todos:
        for ms in t.get("milestones") or []:
            if ms.get("ok") and ms.get("commit_sha"):
                shas[ms["project_id"]] = ms["commit_sha"]
    return shas


def _format_todo_preview_message(
    todo: dict, todo_result: dict, idx: int, total: int,
) -> str:
    """Render the per-todo preview block — what the customer sees
    after each todo's pipeline finishes.
    """
    if isinstance(todo_result.get("manual_step"), dict):
        return _manual.render_preview_block(todo_result["manual_step"], idx, total)
    desc = _strip_internal_ids(_manual.step_title(todo))  # the step's main sentence, never cut with "…"
    ms_list = todo_result.get("milestones") or []

    # A milestone that PARKED for a clarification already delivered its own
    # "planner needs clarification — reply with your answer" via park_and_ask.
    # Do NOT also render "✅ Step done" + "did not fully succeed / send the task
    # again" — that CONTRADICTS the ask (2026-09-11 spec_ad2f27bd: the customer
    # saw "reply with your answer" AND "didn't land, send the task again" for
    # the same step). A parked step is waiting, not failed.
    # 2026-10-29 spec_982def7f: the "⏸ waiting for your answer" banner doubled
    # every question (2 questions + 2 banners in 40 s). The question message
    # already carries the reply hint and the step shows ✋ — say nothing more.
    if any(ms.get("awaiting_user_input") for ms in ms_list):
        return ""

    if todo_result.get("manual_step"):  # settings outside the code: plain instructions, no resend advice
        return _manual.render_step_message(todo, idx, total)
    # Clean step header — no decorative ═ rule. "✅ done" ONLY when the todo
    # actually succeeded; a failed todo must never be crowned "done" above a
    # "did not fully succeed" body (the other half of the 2026-09-11 contradiction).
    head = (
        f"\n✅ *Step {idx + 1} of {total} done*"
        if todo_result.get("ok")
        else f"\n⚠️ *Step {idx + 1} of {total} — needs attention*"
    )
    lines: list[str] = [head]
    if desc:
        lines.append(f"_{desc}_")
    lines.append("")
    # 2026-05-08: detect unreachable preview URLs surfaced by
    # `_execute_milestone`'s post-deploy reachability check. Previously
    # this renderer treated build-success as preview-success and shipped
    # "✅ All projects built successfully" with URLs that returned 502.
    # Now: if ANY milestone has preview_reachable=False, the customer
    # sees the truth + the diagnostic reason + container logs.
    _unreachable_ms = [
        ms for ms in ms_list
        if ms.get("preview_reachable") is False
    ]
    if todo_result.get("ok") and ms_list and not _unreachable_ms:
        # A4: distinguish milestones that genuinely edited code from
        # those that produced no_diff (legitimate "no edits needed in
        # this project"). The "All projects built" header is deferred
        # to spec finalize when L-heavy is on — at the per-todo level
        # we report what each milestone actually did.
        #
        # 2026-05-18 (founder rage): split _edited_ms into two —
        # ms_with_pr (genuine success) vs ms_committed_no_pr (PR opening
        # silently failed → code in git but customer can't review/merge
        # it). Old code lumped both as "✅ Done" with "code committed
        # (N file)" for the no-PR case, lying to the customer. Apple Pay
        # incident: customer saw "Todo 3/3 done — code committed (1 file)"
        # for ms_864d73a9f8fa403 (pr_url='') and assumed the work shipped.
        # It didn't. Now the no-PR path shows ⚠️ explicitly so the
        # customer knows there's nothing to merge.
        _edited_ms = [ms for ms in ms_list if not ms.get("no_diff")]
        _no_diff_ms = [ms for ms in ms_list if ms.get("no_diff")]
        _ms_with_pr = [
            ms for ms in _edited_ms
            if (ms.get("preview_url") or ms.get("pr_url"))
        ]
        _ms_committed_no_pr = [
            ms for ms in _edited_ms
            if not (ms.get("preview_url") or ms.get("pr_url"))
        ]
        if _ms_with_pr:
            lines.append("✅ Done:")
            for ms in _ms_with_pr:
                pname = ms.get("project_name") or "?"
                url = ms.get("preview_url") or ms.get("pr_url") or ""
                stat = (ms.get("diff_stat") or "").strip().splitlines()[-1:] or [""]
                stat_line = f" — {stat[0]}" if stat[0] else ""
                lines.append(f"   • *{pname}*: {url}{stat_line}")
        if _ms_committed_no_pr:
            # No PR URL per todo means two things: L-heavy / preview-gate
            # mode DEFERS the PR to spec finalize (healthy — informative
            # wording); standard mode should have opened it (real failure).
            # 2026-05-18 Apple Pay: the wording must make clear the PR ships
            # at spec end, never imply "code committed" = "shipped".
            _deferred_pr_mode = True
            if _deferred_pr_mode:
                # Healthy in-progress state — PR opens at spec finalize.
                # Clean, plain wording: no "staged"/"todos finish"
                # jargon — the finalize-stage messages ("running the
                # build check" / "opening your pull request") tell the
                # customer what happens next.
                for ms in _ms_committed_no_pr:
                    pname = ms.get("project_name") or "?"
                    nf = len(ms.get("files_changed") or [])
                    fcount = f"{nf} file{'s' if nf != 1 else ''}" if nf else "code"
                    lines.append(f"✅ *{pname}* — {fcount} changed")
            else:
                # Standard mode + no PR URL = genuine failure. Executor
                # was supposed to open the PR immediately.
                lines.append("⚠️ Code changes were made but NO pull request was opened:")
                for ms in _ms_committed_no_pr:
                    pname = ms.get("project_name") or "?"
                    nf = len(ms.get("files_changed") or [])
                    fcount = f" ({nf} file{'s' if nf != 1 else ''})" if nf else ""
                    stat = (ms.get("diff_stat") or "").strip().splitlines()[-1:] or [""]
                    stat_line = f" — {stat[0]}" if stat[0] else ""
                    err = (ms.get("error") or ms.get("pr_open_error") or "").strip()
                    err_line = f" — {scrub_error_for_customer(err)}" if err else ""
                    lines.append(
                        f"   ⚠️ *{pname}*: changes committed locally{fcount}"
                        f"{stat_line}, PR not opened{err_line}"
                    )
                lines.append(
                    "   _The work is in the executor's branch but isn't on "
                    "GitHub yet; it's logged for review._"
                )
        for ms in _no_diff_ms:
            pname = ms.get("project_name") or "?"
            reason = (ms.get("no_diff_reason") or "").strip()
            reason_suffix = f" — {reason}" if reason else ""
            from v2 import owner_internals as _oi  # noqa: PLC0415 — one plain line, reason → PR
            if _oi.enabled():
                lines.append("   " + _oi.no_change_line(pname))
                continue
            lines += _sp._vs.step_lines(ms, f"   • _{pname}: no changes needed{reason_suffix}_")  # ✅ checked + evidence
        lines.append("")
        if idx + 1 < total:
            lines.append(f"➡️ Moving on to Todo {idx + 2}/{total}…")
        # Last-todo case: no further message needed; finalize will
        # send the spec-complete summary.
    elif todo_result.get("ok") and _unreachable_ms:
        # Build succeeded but the running app isn't reachable. Show
        # the customer the truth — don't ship a "✅" link to a 502.
        lines.append(
            "⚠️ Code shipped, but the preview URL isn't responding:"
        )
        for ms in ms_list:
            pname = ms.get("project_name") or "?"
            url = ms.get("preview_url") or ""
            stat = (ms.get("diff_stat") or "").strip().splitlines()[-1:] or [""]
            stat_line = f" — {stat[0]}" if stat[0] else ""
            if ms.get("preview_reachable") is False:
                _http_status = ms.get("preview_http_status")
                _status_line = f"HTTP {_http_status}" if _http_status else "no response"
                _reason = (ms.get("preview_unreachable_reason") or "").strip()
                _logs_tail = (ms.get("preview_container_logs") or "").strip()
                lines.append(
                    f"   ⚠️ *{pname}* ({_status_line}): {url}{stat_line}"
                )
                if _reason:
                    lines.append(f"      _reason:_ {_reason[:300]}")
                if _logs_tail:
                    # Compact: last 6 lines of container logs
                    _tail_lines = _logs_tail.strip().splitlines()[-6:]
                    if _tail_lines:
                        lines.append("      _container log tail:_")
                        for _l in _tail_lines:
                            lines.append(f"        `{_l[:140]}`")
            else:
                # This milestone's preview WAS reachable — show normally
                if url:
                    lines.append(f"   ✅ *{pname}*: {url}{stat_line}")
                else:
                    lines.append(f"   ✅ *{pname}*: built{stat_line}")
        lines.append("")
        lines.append(
            "Most often: the app inside the container binds to "
            "127.0.0.1 instead of 0.0.0.0, OR the Dockerfile's EXPOSE "
            "doesn't match the port the app actually listens on."
        )
        lines.append("")
        lines.append(
            "Reply 📝 <feedback> (e.g. \"fix the bind to 0.0.0.0\") to "
            "have me debug, ✅ to continue anyway (preview will stay "
            "broken until fixed), or ❌ to cancel."
        )
    elif _fcopy.enabled():  # one ❌ block + one honest reason + one next step
        lines = _fcopy.step_failure_lines(todo, todo_result, idx, total, lines)
    else:
        # Mixed or full failure — show per-milestone status.
        lines.append("⚠️ Todo did not fully succeed:")
        for ms in ms_list:
            pname = ms.get("project_name") or "?"
            if ms.get("ok"):
                url = ms.get("preview_url") or ms.get("pr_url") or ""
                tail = f" — {url}" if url else ""
                lines.append(f"   ✅ *{pname}*{tail}")
            elif ms.get("no_diff"):
                reason = ms.get("no_diff_reason", "no changes needed")
                lines.append(f"   ℹ️ *{pname}* — {reason}")
            else:
                # 2026-06-09 — scrub before customer (raw error stays in data.last_error).
                err = scrub_error_for_customer(ms.get("error") or "")
                lines.append(f"   ❌ *{pname}* — {err}")
        lines.append("")
    return "\n".join(lines)


__all__ = [
    "is_v2_enabled",
    "run_per_todo_pipeline_serial_v2",
    "on_preview_reply_v2",
]
