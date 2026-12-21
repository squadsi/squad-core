"""Tests for v2.dag_builder — Phase 4 dependency-aware execution DAG.

Pure module: no I/O, no DB. Tests verify:
  - Node normalization (title required; missing fields default sanely)
  - Explicit edges from depends_on_todos
  - Implicit edges from file-glob overlap (with project-scope filtering)
  - Glob-overlap heuristic correctness (false-positive vs false-negative)
  - Cycle detection
  - Topo-sort layer grouping (Kahn's algorithm semantics)
  - Dangling refs filtered with warning
  - Self-reference filtered with warning
  - Spec-order preservation when many nodes are independent (layer 0)
"""
from __future__ import annotations

from v2.dag_builder import (
    _globs_overlap,
    compute_layers,
    summarize_layers,
)

# ── Helpers ─────────────────────────────────────────────────────────


def _todo(title: str, *, deps: list[str] | None = None,
          globs: list[str] | None = None,
          edit_pids: list[str] | None = None,
          ) -> dict:
    """Build a spec_gen-shaped todo dict (post-validator)."""
    return {
        "description": f"description of {title}",
        "data": {
            "title": title,
            "depends_on_todos": deps or [],
            "touches_files_glob": globs or [],
            "edit_project_ids": edit_pids or ["P1"],
        },
    }


# ── glob overlap helper ─────────────────────────────────────────────


def test_globs_overlap_identical_paths():
    assert _globs_overlap(["src/foo.ts"], ["src/foo.ts"]) is True


def test_globs_overlap_path_matches_glob():
    """Concrete path on one side, glob on the other → should detect."""
    assert _globs_overlap(["src/foo.ts"], ["src/**/*.ts"]) is True
    assert _globs_overlap(["src/**/*.ts"], ["src/foo.ts"]) is True


def test_globs_overlap_shared_prefix_implies_overlap():
    """`src/auth/login.ts` and `src/auth/jwt.ts` both under src/auth/
    — conservative heuristic says they could plausibly overlap (both
    sit under the same dir; touch implies coupling)."""
    assert _globs_overlap(["src/auth/login.ts"], ["src/auth/jwt.ts"]) is True


def test_globs_no_overlap_when_disjoint_dirs():
    assert _globs_overlap(["src/auth/login.ts"], ["src/billing/stripe.ts"]) is False
    assert _globs_overlap(["frontend/src/app.ts"], ["backend/src/main.ts"]) is False


def test_globs_no_overlap_when_empty():
    assert _globs_overlap([], ["src/foo.ts"]) is False
    assert _globs_overlap(["src/foo.ts"], []) is False


# ── Empty / trivial DAGs ────────────────────────────────────────────


def test_empty_todos_yields_empty_layers():
    r = compute_layers([])
    assert r.ok
    assert r.total_todos == 0
    assert r.layers == []
    assert r.max_parallelism == 0
    assert r.critical_path_length == 0


def test_single_todo_one_layer():
    r = compute_layers([_todo("A")])
    assert r.ok
    assert r.total_todos == 1
    assert len(r.layers) == 1
    assert r.layers[0].node_ids == (0,)
    assert r.max_parallelism == 1


def test_titleless_todos_skipped_with_warning():
    """Title-less todos can't be referenced by depends_on_todos →
    drop from DAG with a warning. spec_gen validator should
    prevent this but defense in depth."""
    todos = [
        {"description": "no title", "data": {}},
        _todo("Real one"),
    ]
    r = compute_layers(todos)
    assert r.ok  # warnings don't trip ok=False — only cycles do
    assert r.total_todos == 1
    assert any("no title" in w for w in r.warnings)
    assert r.errors == []


# ── Independent todos → single parallel layer ───────────────────────


def test_n_independent_todos_collapse_to_one_layer():
    """5 todos with NO deps + non-overlapping files → all in layer 0."""
    todos = [
        _todo("A", globs=["src/a/main.ts"], edit_pids=["P1"]),
        _todo("B", globs=["src/b/main.ts"], edit_pids=["P1"]),
        _todo("C", globs=["src/c/main.ts"], edit_pids=["P1"]),
        _todo("D", globs=["src/d/main.ts"], edit_pids=["P1"]),
        _todo("E", globs=["src/e/main.ts"], edit_pids=["P1"]),
    ]
    r = compute_layers(todos)
    assert r.ok
    assert r.critical_path_length == 1
    assert r.max_parallelism == 5
    assert r.layers[0].node_ids == (0, 1, 2, 3, 4)


# ── Linear chain → N layers ─────────────────────────────────────────


def test_linear_chain_via_explicit_deps():
    todos = [
        _todo("A"),
        _todo("B", deps=["A"]),
        _todo("C", deps=["B"]),
        _todo("D", deps=["C"]),
    ]
    r = compute_layers(todos, use_file_overlap=False)  # isolate explicit deps
    assert r.ok
    assert r.critical_path_length == 4
    assert r.max_parallelism == 1
    assert r.layers[0].node_ids == (0,)
    assert r.layers[1].node_ids == (1,)
    assert r.layers[2].node_ids == (2,)
    assert r.layers[3].node_ids == (3,)


# ── Mixed (the expert's example) ────────────────────────────────────


def test_mixed_dag_from_expert_example():
    """Expert's worked example:
    Todo 1 (backend DTO) → Todo 2 (API endpoint) → Todo 3 (Angular svc)
    → Todo 4 (UI component) → Todo 6 (tests)
    Todos 5, 7, 8, 9 independent. Todo 10 depends on all relevant edits.

    Expected layers:
      L0: 1, 5, 7, 8, 9   (5 parallel)
      L1: 2               (waits for 1)
      L2: 3               (waits for 2)
      L3: 4               (waits for 3)
      L4: 6               (waits for 4)
      L5: 10              (waits for all)
    """
    todos = [
        _todo("Backend DTO"),                            # 0
        _todo("API endpoint",  deps=["Backend DTO"]),    # 1
        _todo("Angular svc",   deps=["API endpoint"]),   # 2
        _todo("UI component",  deps=["Angular svc"]),    # 3
        _todo("Translations"),                           # 4
        _todo("Tests",         deps=["UI component"]),   # 5
        _todo("Navbar refactor"),                        # 6
        _todo("Footer bugfix"),                          # 7
        _todo("Docs"),                                   # 8
        _todo("Cleanup",       deps=[                    # 9
            "Backend DTO", "API endpoint", "Angular svc",
            "UI component", "Translations", "Tests",
            "Navbar refactor", "Footer bugfix", "Docs",
        ]),
    ]
    r = compute_layers(todos, use_file_overlap=False)
    assert r.ok
    assert r.critical_path_length == 6
    # Layer 0: independent — 0 (DTO), 4 (Translations), 6 (Navbar), 7 (Footer), 8 (Docs)
    assert set(r.layers[0].node_ids) == {0, 4, 6, 7, 8}
    assert r.layers[1].node_ids == (1,)
    assert r.layers[2].node_ids == (2,)
    assert r.layers[3].node_ids == (3,)
    assert r.layers[4].node_ids == (5,)
    assert r.layers[5].node_ids == (9,)


# ── File-overlap inferred deps ─────────────────────────────────────


def test_file_overlap_adds_implicit_dep():
    """LLM forgot to mark todo B as depending on todo A, but their
    globs overlap on the same file → we add the implicit edge.
    Result: A and B run serially, NOT in parallel."""
    todos = [
        _todo("A", globs=["src/auth/login.ts"], edit_pids=["P1"]),
        _todo("B", globs=["src/auth/login.ts"], edit_pids=["P1"]),
        # No explicit deps on either
    ]
    r = compute_layers(todos, use_file_overlap=True)
    assert r.ok
    # B (id 1) should now depend on A (id 0) implicitly
    assert 0 in r.edges.get(1, set())
    assert r.critical_path_length == 2
    assert r.max_parallelism == 1


def test_file_overlap_respects_project_scope():
    """Same glob path BUT different edit projects → DON'T overlap.
    File globs are repo-relative; different projects = different
    repos = no actual overlap."""
    todos = [
        _todo("A", globs=["src/foo.ts"], edit_pids=["P1"]),
        _todo("B", globs=["src/foo.ts"], edit_pids=["P2"]),
    ]
    r = compute_layers(todos, use_file_overlap=True)
    assert r.ok
    assert r.critical_path_length == 1  # both independent → 1 layer
    assert r.max_parallelism == 2


def test_file_overlap_inferred_when_explicit_dep_missing():
    """B depends on A by glob overlap even though no explicit dep."""
    todos = [
        _todo("A", globs=["src/lib/util.ts"]),
        _todo("B", globs=["src/lib/util.ts"]),  # same file, no explicit dep
        _todo("C", globs=["src/other/main.ts"]),  # totally separate
    ]
    r = compute_layers(todos, use_file_overlap=True)
    assert r.ok
    # A and B serialize; C is independent (can be in L0 with A)
    # L0: {A, C}, L1: {B}
    assert set(r.layers[0].node_ids) == {0, 2}
    assert r.layers[1].node_ids == (1,)


def test_file_overlap_disabled_yields_explicit_only():
    """When use_file_overlap=False, only LLM-declared deps count."""
    todos = [
        _todo("A", globs=["src/lib/util.ts"]),
        _todo("B", globs=["src/lib/util.ts"]),  # would overlap if enabled
    ]
    r = compute_layers(todos, use_file_overlap=False)
    assert r.ok
    # No explicit dep → A and B both in layer 0
    assert len(r.layers) == 1
    assert set(r.layers[0].node_ids) == {0, 1}


# ── Cycle detection ────────────────────────────────────────────────


def test_simple_cycle_detected():
    todos = [
        _todo("A", deps=["B"]),
        _todo("B", deps=["A"]),
    ]
    r = compute_layers(todos, use_file_overlap=False)
    assert not r.ok
    assert any("cycle" in e.lower() for e in r.errors)
    assert r.layers == []


def test_three_node_cycle_detected():
    todos = [
        _todo("A", deps=["C"]),
        _todo("B", deps=["A"]),
        _todo("C", deps=["B"]),
    ]
    r = compute_layers(todos, use_file_overlap=False)
    assert not r.ok
    assert any("cycle" in e.lower() for e in r.errors)


def test_self_reference_filtered_not_cycle():
    """Self-ref dropped with warning; doesn't trip cycle detection.
    Spec_gen validator catches these but defensive."""
    todos = [_todo("A", deps=["A"])]
    r = compute_layers(todos, use_file_overlap=False)
    assert r.ok
    assert any("self-references" in w.lower() for w in r.warnings)
    assert r.layers[0].node_ids == (0,)


# ── Dangling refs filtered with warning ────────────────────────────


def test_dangling_dep_filtered_with_warning():
    todos = [
        _todo("A", deps=["Nonexistent"]),
        _todo("B"),
    ]
    r = compute_layers(todos, use_file_overlap=False)
    assert r.ok
    assert any("nonexistent" in w.lower() for w in r.warnings)
    # Both A and B end up independent
    assert set(r.layers[0].node_ids) == {0, 1}


# ── Multi-parent fan-in ────────────────────────────────────────────


def test_fan_in_dependency():
    """C depends on A and B, both independent → C runs after both
    complete in parallel."""
    todos = [
        _todo("A"),
        _todo("B"),
        _todo("C", deps=["A", "B"]),
    ]
    r = compute_layers(todos, use_file_overlap=False)
    assert r.ok
    assert set(r.layers[0].node_ids) == {0, 1}
    assert r.layers[1].node_ids == (2,)


# ── summarize_layers human-readable output ─────────────────────────


def test_summarize_layers_shape():
    todos = [
        _todo("A"),
        _todo("B", deps=["A"]),
    ]
    r = compute_layers(todos, use_file_overlap=False)
    text = summarize_layers(r)
    assert "2 todos in 2 layer(s)" in text
    assert "layer 0" in text
    assert "layer 1" in text


def test_summarize_invalid_dag_reports_errors():
    todos = [
        _todo("A", deps=["B"]),
        _todo("B", deps=["A"]),
    ]
    r = compute_layers(todos, use_file_overlap=False)
    text = summarize_layers(r)
    assert "INVALID" in text
    assert "cycle" in text.lower()


# ── Stability / determinism ────────────────────────────────────────


def test_layer_node_order_is_sorted():
    """Within a layer, node_ids must be sorted ASC so logs + tests
    are deterministic across runs."""
    todos = [
        _todo("Z"),
        _todo("Y"),
        _todo("X"),
    ]
    r = compute_layers(todos, use_file_overlap=False)
    assert r.ok
    assert r.layers[0].node_ids == (0, 1, 2)
