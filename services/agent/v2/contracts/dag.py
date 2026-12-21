"""Todo dependency DAG resolver.

Phase 2 will read this output to drive parallel execution. Phase 0
only needs the resolver to exist + be correct.

Layered output: each layer is a list of todo indices that can run
concurrently. Layers run serially — every todo in layer N must
commit before any todo in layer N+1 starts. This makes the
"consumer sees producer's merged code" guarantee deterministic.

Edges come from three sources, merged:

  1. Contract producers → consumers
     (A consumer cannot start until the producer's endpoint is
     merged. Otherwise the consumer's planner would have nothing
     to read.)

  2. Same-project todos
     (Two todos sharing a project share a workspace — they can't
     parallel-clone without colliding. The L-heavy pool serializes
     per project today anyway; we encode it explicitly here so the
     DAG output matches reality.)

  3. Explicit `dag` entries from spec_gen
     (Escape hatch for cases the contracts/projects heuristic
     misses — e.g. a database-migration todo that other todos
     depend on but never call.)

Cycles raise `ContractCycle` with the offending todo indices so
spec_gen can surface a concrete repro to the model.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from .schema import Contract


class ContractCycle(ValueError):
    """Raised when the todo dependency graph contains a cycle. The
    instance's `cycle` attribute holds the indices in the offending
    cycle so callers can render a precise diagnostic."""

    def __init__(self, cycle: list[int]):
        self.cycle = cycle
        super().__init__(
            f"todo dependency graph has a cycle through indices "
            f"{cycle} — spec_gen must remove the conflicting "
            f"contract or DAG entry"
        )


@dataclass(frozen=True)
class TodoDep:
    """todo_idx `dependent` cannot start until `prerequisite` is
    committed."""
    prerequisite: int
    dependent: int
    reason: str = ""

    @classmethod
    def from_dict(cls, d: dict) -> "TodoDep":
        return cls(
            prerequisite=int(d.get("prerequisite", -1)),
            dependent=int(d.get("dependent", -1)),
            reason=str(d.get("reason") or ""),
        )

    def to_dict(self) -> dict:
        out = {
            "prerequisite": self.prerequisite,
            "dependent": self.dependent,
        }
        if self.reason:
            out["reason"] = self.reason
        return out


def _build_edges(
    todos: list[dict],
    contracts: list[Contract],
    explicit_deps: list[TodoDep],
) -> dict[int, set[int]]:
    """Returns `{ todo_idx: set(prereq_todo_idxs) }` — i.e. for each
    todo, the set of todos that must finish first."""
    n = len(todos)
    edges: dict[int, set[int]] = {i: set() for i in range(n)}

    # 1. Contract-implied edges
    for c in contracts:
        if c.producer is None:
            continue
        prod_idx = c.producer.todo_idx
        if not (0 <= prod_idx < n):
            continue
        for cons in c.consumers:
            cons_idx = cons.todo_idx
            if not (0 <= cons_idx < n):
                continue
            if cons_idx == prod_idx:
                continue
            edges[cons_idx].add(prod_idx)

    # 2. Same-project edges (order_idx — later todos depend on earlier)
    by_project: dict[str, list[int]] = {}
    for i, t in enumerate(todos):
        pid = ""
        # Todos can describe project via project_ids (list) OR project_id
        if isinstance(t, dict):
            pids = t.get("project_ids")
            if isinstance(pids, list) and pids:
                pid = str(pids[0])
            elif t.get("project_id"):
                pid = str(t["project_id"])
        if pid:
            by_project.setdefault(pid, []).append(i)
    for indices in by_project.values():
        indices.sort()
        for j in range(1, len(indices)):
            edges[indices[j]].add(indices[j - 1])

    # 3. Explicit deps from spec_gen
    for dep in explicit_deps:
        if not (0 <= dep.prerequisite < n) or not (0 <= dep.dependent < n):
            continue
        if dep.prerequisite == dep.dependent:
            continue
        edges[dep.dependent].add(dep.prerequisite)

    return edges


def _detect_cycle(edges: dict[int, set[int]]) -> Optional[list[int]]:
    """DFS-based cycle detector. Returns the cycle as a list of
    node indices, or None if acyclic."""
    WHITE, GRAY, BLACK = 0, 1, 2
    color = {n: WHITE for n in edges}
    parent: dict[int, Optional[int]] = {n: None for n in edges}

    def _dfs(start: int) -> Optional[list[int]]:
        stack: list[tuple[int, iter]] = [(start, iter(sorted(edges[start])))]
        color[start] = GRAY
        while stack:
            node, it = stack[-1]
            try:
                nxt = next(it)
            except StopIteration:
                color[node] = BLACK
                stack.pop()
                continue
            if color[nxt] == GRAY:
                # Reconstruct cycle: nxt … node … parent chain … nxt
                cycle = [nxt]
                cur = node
                while cur is not None and cur != nxt:
                    cycle.append(cur)
                    cur = parent[cur]
                cycle.append(nxt)
                cycle.reverse()
                return cycle
            if color[nxt] == WHITE:
                color[nxt] = GRAY
                parent[nxt] = node
                stack.append((nxt, iter(sorted(edges[nxt]))))
        return None

    for n in sorted(edges):
        if color[n] == WHITE:
            cyc = _dfs(n)
            if cyc:
                return cyc
    return None


def resolve_dag(
    todos: list[dict],
    contracts: Optional[list[Contract]] = None,
    explicit_deps: Optional[list[TodoDep]] = None,
) -> list[list[int]]:
    """Topological-sort `todos` into LAYERS. Each layer's indices
    can run in parallel; layers run serially.

    Args:
        todos:         The spec's todos list (order matters — used for
                       same-project serialization).
        contracts:     The spec's contracts (may be empty).
        explicit_deps: spec_gen-emitted DAG edges (may be empty).

    Returns:
        list of layers; each layer is a sorted list of todo indices.

    Raises:
        ContractCycle: when the merged graph has a cycle.

    Determinism: nodes within a layer are sorted by index so the
    output is reproducible. Layers themselves are emitted in
    topological order.
    """
    if not todos:
        return []
    contracts = contracts or []
    explicit_deps = explicit_deps or []
    edges = _build_edges(todos, contracts, explicit_deps)

    cyc = _detect_cycle(edges)
    if cyc:
        raise ContractCycle(cyc)

    # Kahn's algorithm — compute in-degree, peel zero-in-degree
    # nodes layer by layer.
    in_deg = {n: len(prereqs) for n, prereqs in edges.items()}
    layers: list[list[int]] = []
    remaining = set(edges.keys())

    while remaining:
        layer = sorted(n for n in remaining if in_deg[n] == 0)
        if not layer:
            # Shouldn't happen — _detect_cycle should have caught it.
            # Defensive: surface whatever nodes are stuck.
            raise ContractCycle(sorted(remaining))
        layers.append(layer)
        # Remove this layer; decrement in-degree of dependents.
        for node in layer:
            remaining.discard(node)
        for n in remaining:
            in_deg[n] = sum(
                1 for prereq in edges[n] if prereq in remaining
            )

    return layers


__all__ = [
    "TodoDep",
    "ContractCycle",
    "resolve_dag",
]
