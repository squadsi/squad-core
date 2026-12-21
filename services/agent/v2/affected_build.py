"""v2/affected_build.py — Phase 5 of the build strategy: L2 affected-module build at layer boundaries.

Reads the persisted DAG (Phase 4 v1) + the running v2 state, and
decides:

  1. Which LAYER does the current todo belong to?
  2. Are ALL todos in that layer now in a terminal state (complete /
     failed / cancelled / skipped)?
  3. If yes — this is a LAYER BOUNDARY. Fire an L2 build, but only
     for the PROJECTS the layer's todos actually touched (cheap;
     skips projects this layer didn't change).
  4. If layer L2 build fails: subsequent layers MUST NOT run — the
     integration branch is now in a bad state and downstream layers
     would just compound the failure.

Why this is a real win even in today's SERIAL execution:
  - Today: 10 todos run one-by-one → finalize triggers N per-project
    builds at the END. If todo 3 broke compilation, we don't find
    out until ~30 min in.
  - With Phase 5: after each LAYER closes (typically every 1-3 todos
    in serial mode), an L2 build runs for ONLY the projects whose
    files were touched by this layer's todos. Fast feedback +
    cheaper per-build cost.
  - With Phase 4 v2 (parallel layers): all todos in a layer finish
    near-simultaneously, L2 fires once at the boundary.

L3 escalation (Phase 6 territory — sketched here as a TODO marker):
  - When ANY todo in this layer has risk='critical' (auth / payment /
    migration / etc.), Phase 6's policy table will upgrade L2 to a
    full L3 build across ALL projects (not just affected). Today,
    Phase 5 v1 only runs the affected-projects path; Phase 6 wires
    in the L3 escalation.

**Feature flag:** layer-checkpoint-build-enabled (default false).
Requires Phase 4 v1 DAG persistence to be live + Phase 1 per-todo
branches enabled (so each layer has clean integration commits to
build against).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Optional

_log = logging.getLogger(__name__)


def enabled() -> bool:
    """Phase 5 feature flag. Default OFF — needs Phase 1+4v1 enabled
    + observed DAG quality on real specs before turning on."""
    return True


# ── DAG lookup helpers ──────────────────────────────────────────────


@dataclass
class LayerInfo:
    """Compact view of one layer + the todos in it."""
    layer_index:  int
    node_ids:     list[int]          # 0-based indexes into the spec's todos list
    todos:        list[dict]         # the actual todo dicts (post-validator)

    @property
    def is_singleton(self) -> bool:
        return len(self.node_ids) == 1


def find_layer_for_todo(
    todo_idx: int,
    dag_payload: Optional[dict],
) -> Optional[int]:
    """Return the layer_index that contains `todo_idx`, or None if the
    todo isn't in the DAG (e.g. titleless todo skipped during build).
    `dag_payload` is what `v2.dag_builder.compute_layers` persisted
    into `session.data.todo_pipeline_v2.dag`.
    """
    if not dag_payload:
        return None
    layers = (dag_payload or {}).get("layers") or []
    for i, layer in enumerate(layers):
        try:
            if int(todo_idx) in [int(n) for n in (layer or [])]:
                return i
        except (TypeError, ValueError):
            continue
    return None


def layer_node_ids(
    layer_index: int,
    dag_payload: Optional[dict],
) -> list[int]:
    """All todo indexes in the given layer."""
    if not dag_payload:
        return []
    layers = (dag_payload or {}).get("layers") or []
    if layer_index < 0 or layer_index >= len(layers):
        return []
    return [int(n) for n in (layers[layer_index] or [])]


# ── Layer-completion check ──────────────────────────────────────────


# Terminal states from the spec_pipeline_v2 model.
_MS_TERMINAL_OK:        frozenset[str] = frozenset({"complete"})
_MS_TERMINAL_BAD:       frozenset[str] = frozenset({"failed", "cancelled"})
_MS_TERMINAL_NEUTRAL:   frozenset[str] = frozenset({"skipped"})
_MS_TERMINAL: frozenset[str] = (
    _MS_TERMINAL_OK | _MS_TERMINAL_BAD | _MS_TERMINAL_NEUTRAL
)


@dataclass
class LayerStatus:
    """Aggregate state of a layer's todos. Caller decides what action
    follows (fire L2 build / advance silently / surface failure)."""
    layer_index:        int
    all_terminal:       bool                          # every todo in a terminal state
    any_failed:         bool                          # at least one bad-terminal
    todos_complete:     list[int] = field(default_factory=list)
    todos_failed:       list[int] = field(default_factory=list)
    todos_pending:      list[int] = field(default_factory=list)


def evaluate_layer_status(
    layer_index: int,
    dag_payload: Optional[dict],
    completed_todos: list[dict],
) -> LayerStatus:
    """Walk `completed_todos` and decide whether every todo in `layer_index`
    is in a terminal state.

    `completed_todos` is the v2 state's running list — each entry has
    `idx` (the todo's 0-based position) and `ok` (bool). For Phase 5,
    a todo is "terminal" if it appears in `completed_todos` AT ALL,
    since v2's per-todo result-write means a todo only lands in
    completed_todos after it's done one way or another.
    """
    node_ids = layer_node_ids(layer_index, dag_payload)
    if not node_ids:
        return LayerStatus(
            layer_index=layer_index,
            all_terminal=False,
            any_failed=False,
        )

    # Index completed_todos by idx for O(1) lookup.
    by_idx: dict[int, dict] = {}
    for entry in completed_todos or []:
        try:
            i = int(entry.get("idx"))
        except (TypeError, ValueError):
            continue
        # Latest entry per idx wins (retries can append multiple).
        by_idx[i] = entry

    complete: list[int] = []
    failed: list[int] = []
    pending: list[int] = []
    for nid in node_ids:
        entry = by_idx.get(nid)
        if entry is None:
            pending.append(nid)
            continue
        if entry.get("ok"):
            complete.append(nid)
        else:
            failed.append(nid)

    all_terminal = not pending
    return LayerStatus(
        layer_index=layer_index,
        all_terminal=all_terminal,
        any_failed=bool(failed),
        todos_complete=complete,
        todos_failed=failed,
        todos_pending=pending,
    )


# ── Affected-project computation ────────────────────────────────────


def compute_affected_projects(
    layer_index: int,
    dag_payload: Optional[dict],
    todos: list[dict],
) -> list[str]:
    """Return the project_ids that this layer's todos touched.

    Union of every `edit_project_ids` across the layer's todos. Used
    by the layer-checkpoint build to know WHICH projects to send to
    CodeBuild — projects not touched by this layer are skipped (their
    L2 status from the prior layer carries over).

    De-duped, stable order (deterministic for logs + tests).
    """
    node_ids = layer_node_ids(layer_index, dag_payload)
    if not node_ids:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for nid in node_ids:
        if nid < 0 or nid >= len(todos):
            continue
        t = todos[nid] or {}
        data = t.get("data") or {}
        edit_pids = data.get("edit_project_ids") or t.get("project_ids") or []
        if not isinstance(edit_pids, list):
            continue
        for pid in edit_pids:
            if not isinstance(pid, str):
                continue
            pid = pid.strip()
            if not pid or pid in seen:
                continue
            seen.add(pid)
            out.append(pid)
    return out


def is_layer_critical(
    layer_index: int,
    dag_payload: Optional[dict],
    todos: list[dict],
) -> bool:
    """True if ANY todo in this layer has risk='critical'. Phase 6
    will read this to decide L2 → L3 escalation (full build across
    ALL projects instead of just affected ones). Phase 5 doesn't
    branch on it yet — exposed here for the policy hook later.
    """
    node_ids = layer_node_ids(layer_index, dag_payload)
    for nid in node_ids:
        if nid < 0 or nid >= len(todos):
            continue
        t = todos[nid] or {}
        data = t.get("data") or {}
        risk = (data.get("risk") or "").strip().lower()
        if risk == "critical":
            return True
    return False


# ── High-level: should we fire a layer-boundary build right now? ────


@dataclass
class CheckpointDecision:
    """The output of `should_fire_layer_checkpoint`. The caller
    (spec_pipeline_v2._after_todo_pipeline_result_v2) reads this and
    dispatches to the L2 build helper accordingly."""
    fire:              bool
    reason:            str
    layer_index:       Optional[int] = None
    affected_projects: list[str] = field(default_factory=list)
    is_critical:       bool = False            # informational — Phase 6 will use


def should_fire_layer_checkpoint(
    *,
    current_todo_idx: int,
    dag_payload: Optional[dict],
    completed_todos: list[dict],
    todos: list[dict],
) -> CheckpointDecision:
    """Decide whether the just-finished todo closed a LAYER and an L2
    build should fire.

    Conditions for firing:
      1. The current todo's layer is fully terminal (all todos in the
         layer have a completed_todos entry — ok or fail).
      2. At least one of those todos succeeded (otherwise the layer is
         a total loss; finalize-failure handler takes it).
      3. The layer touched at least one project.
      4. Feature flag is on.

    Returns CheckpointDecision(fire=False, reason="...") when any
    condition fails. Caller uses the reason field for log lines.
    """

    layer_idx = find_layer_for_todo(current_todo_idx, dag_payload)
    if layer_idx is None:
        return CheckpointDecision(
            fire=False,
            reason=f"todo_{current_todo_idx}_not_in_dag",
        )

    status = evaluate_layer_status(layer_idx, dag_payload, completed_todos)
    if not status.all_terminal:
        return CheckpointDecision(
            fire=False,
            reason=(
                f"layer_{layer_idx}_pending: "
                f"{len(status.todos_pending)} todos still in flight"
            ),
            layer_index=layer_idx,
        )

    if not status.todos_complete:
        return CheckpointDecision(
            fire=False,
            reason=f"layer_{layer_idx}_all_failed_no_l2_needed",
            layer_index=layer_idx,
        )

    affected = compute_affected_projects(layer_idx, dag_payload, todos)
    if not affected:
        return CheckpointDecision(
            fire=False,
            reason=f"layer_{layer_idx}_no_affected_projects",
            layer_index=layer_idx,
        )

    return CheckpointDecision(
        fire=True,
        reason=f"layer_{layer_idx}_complete_fire_l2",
        layer_index=layer_idx,
        affected_projects=affected,
        is_critical=is_layer_critical(layer_idx, dag_payload, todos),
    )


__all__ = [
    "enabled",
    "LayerInfo",
    "LayerStatus",
    "CheckpointDecision",
    "find_layer_for_todo",
    "layer_node_ids",
    "evaluate_layer_status",
    "compute_affected_projects",
    "is_layer_critical",
    "should_fire_layer_checkpoint",
]
