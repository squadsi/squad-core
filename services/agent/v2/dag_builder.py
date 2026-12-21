"""v2/dag_builder.py — Phase 4 of the build strategy: dependency-aware execution DAG.

Reads each todo's `data.depends_on_todos` (LLM-emitted, Phase 3) +
`data.touches_files_glob` (Phase 3) and produces:

  - An adjacency list of explicit + implicit dependencies
  - A topologically-sorted list of EXECUTION LAYERS — each layer is a
    set of todos that can run in parallel; layers run serially
  - File-overlap verification: a todo whose globs overlap a PRIOR
    todo's globs gets an IMPLICIT dependency on that prior todo,
    even if the LLM didn't emit one. Catches the common "LLM forgot
    that these two touch the same file" mistake.

**Pure module — no I/O, no DB, no LLM calls, no async.** Phase 4's
scheduler imports `compute_layers` and runs each layer via
`asyncio.gather`. Failure modes here are limited to:
  - Cycle detected → returned in `errors`; caller falls back to v2's
    serial flow rather than executing a broken DAG.
  - All other inputs (missing fields, type drift, dangling refs) →
    validator already cleaned them in spec_generator, but we
    defensively normalize again here.

Same-project serialization happens INSIDE a layer (Phase 4 v1 scope):
if a layer contains two todos that both edit project P, they get
split into sub-batches (todo-A then todo-B) so they don't collide
on the same workspace. Phase 4 v2 may add worktree-per-todo to
parallelize same-project layers; for v1, simple serialization is
safe and correct.
"""
from __future__ import annotations

import fnmatch
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Iterable, Optional

from observability.logging import get_logger as _get_logger

_log_dag = _get_logger("squadcode.dag_builder")


@dataclass
class DAGNode:
    """One todo, normalized for graph processing.

    `id` is just the index in the original todos list — stable,
    deterministic, doesn't need DB IDs (which may not be assigned
    yet at DAG-build time).
    """
    id:                 int
    title:              str
    edit_project_ids:   tuple[str, ...]
    depends_on_titles:  tuple[str, ...]
    touches_globs:      tuple[str, ...]


@dataclass
class DAGLayer:
    """One execution layer — the set of nodes that run in parallel
    (modulo same-project sub-batching, handled by the scheduler)."""
    index:    int
    node_ids: tuple[int, ...]

    @property
    def is_singleton(self) -> bool:
        return len(self.node_ids) == 1


@dataclass
class DAGResult:
    nodes:    list[DAGNode]
    layers:   list[DAGLayer]
    edges:    dict[int, set[int]] = field(default_factory=dict)  # child_id → set of parent_ids
    # FATAL — non-empty means caller falls back to v2's serial flow.
    # Only cycles populate this list today.
    errors:   list[str] = field(default_factory=list)
    # NON-FATAL — dangling refs, self-refs, title-less todos, etc.
    # Caller can still use the DAG; warnings are for ops visibility.
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """True when the DAG is usable — i.e. no FATAL errors. Warnings
        don't flip this; they're advisory."""
        return not self.errors

    @property
    def total_todos(self) -> int:
        return len(self.nodes)

    @property
    def max_parallelism(self) -> int:
        """Widest layer — the upper bound on parallel todos for this spec."""
        return max((len(L.node_ids) for L in self.layers), default=0)

    @property
    def critical_path_length(self) -> int:
        """Number of layers — the lower bound on serial steps (depth of
        the DAG). For a spec with N todos all independent: 1 layer.
        For N todos in a single chain: N layers."""
        return len(self.layers)


# ── Normalization ──────────────────────────────────────────────────


def _normalize_todo_to_node(idx: int, todo: dict) -> Optional[DAGNode]:
    """Convert a spec_generator todo dict to a DAGNode. Returns None
    for inputs we can't / shouldn't include in the DAG (e.g. todos
    missing a title — should never happen after spec_gen validation,
    but defensive)."""
    if not isinstance(todo, dict):
        return None
    data = todo.get("data") or {}
    title = (data.get("title") or "").strip()
    if not title:
        # Title-less todos can't be referenced by depends_on_todos,
        # so they're orphans in the graph. Treat as "no node" and let
        # caller log + skip them. The spec_gen validator should never
        # produce title-less todos but data drift happens.
        return None

    edit_pids_raw = data.get("edit_project_ids") or todo.get("project_ids") or []
    if isinstance(edit_pids_raw, list):
        edit_pids = tuple(p for p in edit_pids_raw if isinstance(p, str) and p.strip())
    else:
        edit_pids = ()

    deps_raw = data.get("depends_on_todos") or []
    if isinstance(deps_raw, list):
        deps = tuple(d for d in deps_raw if isinstance(d, str) and d.strip())
    else:
        deps = ()

    globs_raw = data.get("touches_files_glob") or []
    if isinstance(globs_raw, list):
        globs = tuple(g for g in globs_raw if isinstance(g, str) and g.strip())
    else:
        globs = ()

    return DAGNode(
        id=idx,
        title=title,
        edit_project_ids=edit_pids,
        depends_on_titles=deps,
        touches_globs=globs,
    )


# ── File-overlap verification ──────────────────────────────────────


def _globs_overlap(a: Iterable[str], b: Iterable[str]) -> bool:
    """True if any glob in `a` could match any path in `b` — or
    vice-versa, OR if the two sets share a directory in their paths.

    We can't test fnmatch directly on two globs (they're patterns not
    paths), so we approximate by:
      1. Identical paths → overlap.
      2. Path matches the other side's glob via fnmatch → overlap.
      3. Same DIRECTORY (one's dirname == the other's dirname, or
         one's dirname is a prefix of the other's) → overlap.
         Conservative: two files in the same dir are likely related
         and may import each other.
      4. One glob's non-wildcard prefix is a prefix of the other's →
         overlap (e.g. `src/auth/**/*.ts` vs `src/auth/login.ts`).

    INTENTIONALLY conservative — false positives (treating non-
    overlapping globs as overlapping) just force serial execution
    where parallel would have been safe, which costs TIME but is
    never INCORRECT. False negatives (missing a real overlap) could
    cause a race — much worse. So we err toward "yes, overlap."
    """
    if not a or not b:
        return False
    a_list = list(a)
    b_list = list(b)
    for pa in a_list:
        for pb in b_list:
            # 1. Identical
            if pa == pb:
                return True

            # 2. Concrete path matches the other side's glob
            pa_concrete = "*" not in pa and "?" not in pa and "[" not in pa
            pb_concrete = "*" not in pb and "?" not in pb and "[" not in pb
            if pa_concrete and fnmatch.fnmatch(pa, pb):
                return True
            if pb_concrete and fnmatch.fnmatch(pb, pa):
                return True

            # 3. Directory overlap — strip the basename for concrete
            #    paths, take the non-glob prefix for globs. Compare.
            #    NB: dirname of "src/foo.ts" is "src" (a sentinel
            #    bare-token), so the prefix-match below catches it.
            pa_dir = _dir_for_overlap(pa, is_concrete=pa_concrete)
            pb_dir = _dir_for_overlap(pb, is_concrete=pb_concrete)
            if pa_dir and pb_dir:
                # If they share a non-trivial directory prefix
                # (at LEAST one path segment), treat as overlap.
                if pa_dir == pb_dir:
                    return True
                if (pa_dir + "/").startswith(pb_dir + "/"):
                    return True
                if (pb_dir + "/").startswith(pa_dir + "/"):
                    return True

            # 4. Non-glob prefix overlap (broad globs like src/foo/**/*)
            pa_pfx = _non_glob_prefix(pa)
            pb_pfx = _non_glob_prefix(pb)
            if pa_pfx and pb_pfx and pa_pfx != pb_pfx:
                # Require they share at least one path separator —
                # otherwise "src/foo.ts" and "scripts/bar.ts" both
                # have prefix "s" which would be a false positive.
                if "/" in pa_pfx and "/" in pb_pfx:
                    if pa_pfx.startswith(pb_pfx) or pb_pfx.startswith(pa_pfx):
                        return True
    return False


def _dir_for_overlap(path: str, *, is_concrete: bool) -> str:
    """Return the directory portion of a path/glob, suitable for
    overlap-by-directory comparison. Concrete paths: rsplit on '/'.
    Globs: take the non-wildcard prefix, then strip trailing '/'.
    """
    if is_concrete:
        if "/" in path:
            return path.rsplit("/", 1)[0]
        return path  # bare filename — treat as root-level
    pfx = _non_glob_prefix(path)
    return pfx.rstrip("/")


def _non_glob_prefix(glob: str) -> str:
    """Return the part of `glob` before the first wildcard char."""
    for i, c in enumerate(glob):
        if c in ("*", "?", "["):
            return glob[:i]
    return glob


# ── Edge construction ─────────────────────────────────────────────


def _build_edges(
    nodes: list[DAGNode],
    *,
    use_file_overlap: bool = True,
) -> tuple[dict[int, set[int]], list[str]]:
    """Return (edges, warnings).

    `edges[child_id] = set of parent_ids` — child waits for all parents
    to finish before running.

    Two passes:
      Pass 1: Explicit edges from each node's `depends_on_titles`.
              Title → id resolution via the nodes' own titles.
              Dangling refs already filtered by spec_gen validator —
              if any slip through, log as warning + ignore.
      Pass 2 (when `use_file_overlap=True`): For each pair (A, B) where
              A appears BEFORE B in the input order AND their globs
              overlap AND no path A → B exists yet in the DAG, add
              implicit edge A → B.
    """
    warnings: list[str] = []
    title_to_id: dict[str, int] = {}
    for n in nodes:
        if n.title in title_to_id:
            # Duplicate titles — spec_gen validator catches this but
            # be defensive. Last-wins; warn so we know.
            warnings.append(
                f"duplicate title {n.title!r} (id {title_to_id[n.title]} "
                f"and id {n.id}); using latest"
            )
        title_to_id[n.title] = n.id

    edges: dict[int, set[int]] = defaultdict(set)

    # Pass 1: explicit deps
    for n in nodes:
        for dep_title in n.depends_on_titles:
            dep_id = title_to_id.get(dep_title)
            if dep_id is None:
                # Dangling — spec_gen should've dropped these, but
                # log and skip rather than crash.
                warnings.append(
                    f"node {n.id} ({n.title!r}) depends on unknown "
                    f"todo {dep_title!r}; skipping edge"
                )
                continue
            if dep_id == n.id:
                # Self-reference — should be filtered by spec_gen
                # validator too, but defensive.
                warnings.append(
                    f"node {n.id} ({n.title!r}) self-references; skipping"
                )
                continue
            edges[n.id].add(dep_id)

    # Pass 2: file-overlap implicit deps. For each pair (A, B) with
    # A.id < B.id (preserves spec order — earlier todos = parents):
    if use_file_overlap:
        for i, parent in enumerate(nodes):
            for j in range(i + 1, len(nodes)):
                child = nodes[j]
                # Skip if no globs on either side — nothing to compare.
                if not parent.touches_globs or not child.touches_globs:
                    continue
                # Skip if they edit disjoint project sets — file globs
                # are repo-relative; if projects don't overlap, the
                # globs literally can't hit the same files.
                if parent.edit_project_ids and child.edit_project_ids:
                    if not (set(parent.edit_project_ids)
                            & set(child.edit_project_ids)):
                        continue
                if _globs_overlap(parent.touches_globs, child.touches_globs):
                    # Implicit dep — if not already in the explicit
                    # set, add it. (If LLM emitted the explicit dep
                    # too, no harm — set absorbs the duplicate.)
                    edges[child.id].add(parent.id)

    return dict(edges), warnings


# ── Cycle detection + topo sort ────────────────────────────────────


def _topo_sort_layers(
    nodes: list[DAGNode],
    edges: dict[int, set[int]],
) -> tuple[list[DAGLayer], Optional[str]]:
    """Kahn's algorithm grouping by layer (BFS over the DAG).

    Returns (layers, error). On cycle: ([], "cycle: <node_ids>").
    """
    # Reverse adjacency: parent_id → set of child_ids it unlocks.
    children: dict[int, set[int]] = defaultdict(set)
    indegree: dict[int, int] = {n.id: 0 for n in nodes}
    for child_id, parents in edges.items():
        if child_id not in indegree:
            continue
        for p in parents:
            if p not in indegree:
                continue
            children[p].add(child_id)
            indegree[child_id] += 1

    layers: list[DAGLayer] = []
    remaining = set(indegree.keys())
    layer_idx = 0
    while remaining:
        ready = sorted(nid for nid in remaining if indegree[nid] == 0)
        if not ready:
            # All remaining nodes have positive indegree → there's a cycle.
            return [], (
                f"cycle detected among nodes {sorted(remaining)} "
                f"(indegrees: " +
                ", ".join(f"{nid}:{indegree[nid]}" for nid in sorted(remaining))
                + ")"
            )
        layers.append(DAGLayer(index=layer_idx, node_ids=tuple(ready)))
        layer_idx += 1
        for nid in ready:
            remaining.discard(nid)
            for c in children.get(nid, set()):
                indegree[c] -= 1
    return layers, None


# ── Public API ─────────────────────────────────────────────────────



def serial_order(n_todos: int, edges: dict) -> list:
    """PURE. The order the forced-serial chain runs the todos in: index order, except that a todo never runs before
    a prerequisite the spec already declared (explicit dag / contract edges). spec_6c22aa7fa587461c (Alex
    2026-11-24): «todo 1 needs todo 4» + the index chain 3→… made a cycle, the DAG was dropped and the front-end
    step ran before the back-end it depends on. serial-topo-order off (or a cycle in the declared edges) =
    plain index order."""
    plain = list(range(n_todos))
    try:
        need = {i: {p for p in (edges.get(i) or ()) if 0 <= p < n_todos and p != i} for i in plain}
        done: list = []
        left = set(plain)
        while left:
            ready = [i for i in sorted(left) if need[i] <= set(done)]
            if not ready:
                return plain                     # the declared edges themselves cycle: keep the old order
            done.append(ready[0])
            left.discard(ready[0])
        return done
    except Exception as e:  # noqa: BLE001
        _log_dag.warning("dag.serial_order_failed", error=type(e).__name__)
        return plain

def compute_layers(
    todos: list[dict],
    *,
    use_file_overlap: bool = True,
    contracts: Optional[list[dict]] = None,
    explicit_deps: Optional[list[dict]] = None,
    contracts_inferred: str = "",
    parallelize_locked: bool = True,
) -> DAGResult:
    """Top-level DAG build. Pass in spec_gen output `todos`, get back
    a DAGResult with topo-sorted layers + edges + warnings/errors.

    On cycle: result.ok=False, layers=[], errors=[<reason>]. Caller
    (Phase 4 scheduler) should fall back to v2's strictly-serial
    execution rather than try to run a broken DAG.

    On success: result.ok=True; iterate `result.layers` in order,
    running each layer's `node_ids` in parallel.

    Phase 2 contract-aware edges (2026-06-04):
      * `contracts` — list of contract dicts emitted by spec_gen. Each
        contract's producer.todo_idx → consumer.todo_idx is added as
        a hard edge.
      * `explicit_deps` — list of `{prerequisite, dependent}` dicts
        from spec_gen's `dag` array (escape hatch for orderings that
        contracts can't express).
      * `contracts_inferred` — when set to "forced_serial" (set by
        spec_gen's implicit-contract fallback for multi-project specs
        with no contracts), every consecutive pair becomes a hard
        edge → entire spec serializes. Loses parallelism, preserves
        correctness when the model forgot to declare contracts.
      * `parallelize_locked` — contract-state-aware ordering (2026-07-22).
        When True (default), a LOCKED contract's producer→consumer edge is
        DROPPED so cross-repo parties build in parallel (the locked contract
        is the fixed law; route_lock binds each party to it and STEP C
        verifies convergence at finalize). PROPOSED contracts keep the edge
        (producer-first + feed-forward). Kill-switch via the caller's flag.
    """
    nodes: list[DAGNode] = []
    skipped: list[str] = []
    for idx, t in enumerate(todos or []):
        n = _normalize_todo_to_node(idx, t)
        if n is None:
            skipped.append(f"todo at idx {idx} has no title; skipping")
            continue
        nodes.append(n)

    edges, edge_warnings = _build_edges(nodes, use_file_overlap=use_file_overlap)

    # ── Phase 2 contract-implied edges ─────────────────────────────────
    # Spec_gen emits cross-todo contracts at creation time. The producer
    # todo must commit before any consumer todo starts — otherwise the
    # consumer's planner has nothing to read. Add a hard edge per
    # consumer; out-of-range indices are silently dropped (spec_gen
    # validator already rejects those, this is defensive).
    n_todos = len(nodes)
    _parallelized_locked = 0
    if contracts:
        for c in contracts:
            try:
                # ── Contract-state-aware ordering (2026-07-22) ──────────
                # A LOCKED contract is a fixed law: every party builds
                # against the CONTRACT (route_lock enforces party→contract,
                # not party→party) and STEP C catches any drift at finalize.
                # Cross-repo, the consumer's repo cannot see the producer's
                # UNMERGED branch anyway, so a producer→consumer ordering
                # edge buys nothing but latency — the three OTP repos could
                # build at the same time. Drop the edge for locked contracts;
                # keep it while the contract is still PROPOSED (there the
                # producer's real implementation becomes the source of truth
                # and feed-forward saves a repair round). Same-project
                # ordering is preserved independently by the file-overlap
                # pass above (shared workspace clone).
                if str((c or {}).get("grounding") or "") == "invented":
                    continue   # a hallucinated endpoint orders nothing
                _cstatus = str((c or {}).get("status") or "proposed").lower()
                prod = (c or {}).get("producer") or {}
                prod_idx = int(prod.get("todo_idx", -1))
                if not (0 <= prod_idx < n_todos):
                    continue
                for cons in (c or {}).get("consumers") or []:
                    cons_idx = int(cons.get("todo_idx", -1))
                    if not (0 <= cons_idx < n_todos):
                        continue
                    if cons_idx == prod_idx:
                        continue
                    # 2026-10-29 spec_982def7f: an endpoint this request still has to
                    # CREATE is a real dependency — the consumer's planner found
                    # nothing and asked the customer. Keep the edge (producer first).
                    if parallelize_locked and _cstatus == "locked" and not (c or {}).get("producer_creates"):
                        _parallelized_locked += 1
                        continue
                    edges.setdefault(cons_idx, set()).add(prod_idx)
            except (TypeError, ValueError, AttributeError):
                # Bad contract shape — spec_gen validator should reject
                # before we ever see it; defensively skip.
                edge_warnings.append(
                    f"contract {c.get('id', '?')!r}: malformed party "
                    "shape, edge skipped"
                )

    # ── Explicit DAG entries from spec_gen ────────────────────────────
    if explicit_deps:
        for dep in explicit_deps:
            try:
                pre = int((dep or {}).get("prerequisite", -1))
                dep_idx = int((dep or {}).get("dependent", -1))
                if not (0 <= pre < n_todos) or not (0 <= dep_idx < n_todos):
                    continue
                if pre == dep_idx:
                    continue
                edges.setdefault(dep_idx, set()).add(pre)
            except (TypeError, ValueError, AttributeError):
                edge_warnings.append(
                    f"explicit_dep {dep!r}: malformed; edge skipped"
                )

    # ── Forced-serial fallback ────────────────────────────────────────
    # When spec_gen could not produce explicit contracts for a
    # multi-project spec, the implicit-contract fallback set this flag.
    # Serialize EVERY consecutive pair so the spec runs strictly in
    # order — safe but loses parallelism. The customer can revise the
    # spec to add explicit contracts to unlock parallel execution.
    if contracts_inferred == "forced_serial" and n_todos >= 2:
        _order = serial_order(n_todos, edges)
        for _prev, _child in zip(_order, _order[1:]):
            edges.setdefault(_child, set()).add(_prev)
        edge_warnings.append(
            "forced_serial: implicit-contract fallback collapsed the DAG "
            "to a single chain (no parallelism). Customer can declare "
            "explicit contracts to unlock parallel execution."
        )

    if _parallelized_locked:
        edge_warnings.append(
            f"contract_dag_parallel: {_parallelized_locked} locked-contract "
            "producer→consumer edge(s) dropped — those repos run in parallel "
            "(route_lock + STEP C guarantee convergence)."
        )

    layers, cycle_err = _topo_sort_layers(nodes, edges)

    # Cycles are FATAL — caller must fall back to v2's serial flow.
    # Everything else (dangling refs, self-refs, title-less todos) is
    # advisory — the DAG is still usable; flag for ops visibility.
    errors: list[str] = [cycle_err] if cycle_err else []
    warnings: list[str] = skipped + edge_warnings

    return DAGResult(
        nodes=nodes,
        layers=layers,
        edges=edges,
        errors=errors,
        warnings=warnings,
    )


def summarize_layers(result: DAGResult) -> str:
    """One-line-per-layer text summary, suitable for log lines or
    admin-panel rendering. Doesn't contain newlines in each layer
    block — pure ASCII, copy-paste-friendly."""
    if not result.ok:
        return f"[DAG INVALID] errors: {'; '.join(result.errors)[:300]}"
    if not result.layers:
        return "[DAG empty] no todos"
    lines = [
        f"DAG: {result.total_todos} todos in {result.critical_path_length} "
        f"layer(s), max parallelism {result.max_parallelism}",
    ]
    by_id = {n.id: n for n in result.nodes}
    for layer in result.layers:
        names = [by_id[nid].title[:40] for nid in layer.node_ids]
        lines.append(
            f"  layer {layer.index}: {len(layer.node_ids)} parallel — "
            + ", ".join(f"#{nid}:{name!r}" for nid, name in zip(layer.node_ids, names))
        )
    return "\n".join(lines)


__all__ = [
    "DAGNode",
    "DAGLayer",
    "DAGResult",
    "compute_layers",
    "summarize_layers",
]
