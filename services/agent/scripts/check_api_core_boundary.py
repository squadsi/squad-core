#!/usr/bin/env python3
"""Architecture barrier (Priority #2): the API edge must not import the Core.

The API edge (``main`` / ``api`` / ``routers``) must NOT reach into the Core
(``claude_runner`` / ``v2.orchestration`` / ``v2.agents`` / ``atlas``) in-process.
All Core work goes through the ARQ seam instead — ``job_queue.enqueue_*`` → worker.
That is the security boundary: if the public API is breached, the attacker gets
enqueue + read-status only — not model keys, the core DB, or arbitrary execution.

Why a hand-rolled guard and not import-linter: import-linter's graph builder
(grimp) only roots *packages*, and the biggest offender — ``main.py`` — plus
``claude_runner.py`` are top-level single-file modules it refuses to root
(``grimp.exceptions.NotATopLevelModule``). This AST scan covers them uniformly,
needs no new dependency, and rides the existing pytest CI.

How it enforces: it scans every edge file for *direct* imports of Core modules
(including function-level imports), compares against a frozen BASELINE of the
pre-existing debt, and fails on any NEW edge. Each decoupling PR (route the call
via ``job_queue.enqueue_*``) deletes one BASELINE line; the barrier is "done"
when BASELINE is empty.

Run standalone:  python scripts/check_api_core_boundary.py   (exit 1 on a new edge)
Enforced in CI:  tests/test_api_core_boundary.py
"""
from __future__ import annotations

import ast
import glob
import os

# Repo's agent service root (this file lives in <root>/scripts/).
AGENT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# The API edge — thin, public-facing. Must not hold Core in-process.
EDGE_GLOBS = ("main.py", "api/*.py", "routers/*.py")

# The Core — model keys, orchestration, execution, knowledge graph. Worker-only.
CORE_PREFIXES = ("claude_runner", "v2.orchestration", "v2.agents", "atlas")

# Pre-existing API→Core debt, frozen 2026-06-20. Peel off one per decoupling PR.
# Format: "<importer module> -> <imported module>".
BASELINE: frozenset[str] = frozenset({
    "api.admin -> atlas.clustering",
    "api.admin -> atlas.glossary",
    "api.admin -> atlas.narratives",
    "api.admin_atlas -> atlas",
    "api.admin_previews -> v2.orchestration",
    # /heal operator endpoint: was -> spec_pipeline (the god-module); the
    # finalize-PR-open-zombie fix (2026-07-10) lifted its open-PR logic into the
    # small purpose-built v2.orchestration.finalize_recovery (shared by /heal +
    # the recovery_agent sweep), so the same operator crossing now targets a
    # dedicated module instead of the 10k-LOC pipeline. Still one API→Core edge.
    "api.admin_specs_lifecycle -> v2.orchestration.finalize_recovery",
    "api.specs -> v2.orchestration",
    "main -> claude_runner",
    "main -> v2.agents",
    "main -> v2.orchestration",
    "main -> v2.orchestration.action_dispatch",
    "main -> v2.orchestration.feedback_window",
    "main -> v2.orchestration.spec_orchestrator",
    # Tier 0 peeled (2026-06-20) → contracts.*: main→command_parser,
    # main→webhook_contract, api.admin_llm_providers→claude_runner (model_out_limit).
    # main→claude_runner stays: it also pulls _get_litellm_model (DB-backed, Core).
    # Tier 1 peeled (2026-06-20): api.agent_status→background_utils → observability.error_buffer;
    # routers.best_practices→spec_pipeline → best_practices.loaders.
    # Deferred: api.specs→v2.orchestration (transitions ref-vocabulary is entangled —
    # needs its own move of EntityType/regexes/RefLookup to a neutral module).
})


def _is_core(module: str | None) -> bool:
    return bool(module) and any(
        module == p or module.startswith(p + ".") for p in CORE_PREFIXES
    )


def _module_name(path: str, root: str) -> str:
    rel = os.path.relpath(path, root)[:-3]  # strip ".py"
    if rel.endswith("/__init__"):
        rel = rel[: -len("/__init__")]
    return rel.replace(os.sep, ".")


def find_edges(root: str = AGENT_ROOT) -> set[str]:
    """Return every direct API-edge → Core import as ``"importer -> imported"``."""
    edges: set[str] = set()
    for pattern in EDGE_GLOBS:
        for path in glob.glob(os.path.join(root, pattern)):
            try:
                tree = ast.parse(open(path, encoding="utf-8", errors="replace").read())
            except SyntaxError:
                continue
            importer = _module_name(path, root)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if _is_core(alias.name):
                            edges.add(f"{importer} -> {alias.name}")
                elif isinstance(node, ast.ImportFrom):
                    # Ignore relative imports (node.level > 0): never reach Core.
                    if node.level == 0 and _is_core(node.module):
                        edges.add(f"{importer} -> {node.module}")
    return edges


def main() -> int:
    edges = find_edges()
    new = sorted(edges - BASELINE)
    stale = sorted(BASELINE - edges)  # baseline lines that can now be deleted

    if stale:
        print("✓ baseline entries now resolved (delete these lines):")
        for s in stale:
            print(f"    {s}")
    if new:
        print("\n✗ NEW API→Core import(s) detected — the API edge must stay thin.")
        print("  Route the work through the ARQ seam (job_queue.enqueue_*) instead,")
        print("  or, if truly edge-safe, add the line to BASELINE with justification:")
        for e in new:
            print(f"    {e}")
        return 1

    print(f"✓ API↔Core boundary clean — {len(edges)} baselined edge(s), 0 new.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
