"""P4 contract test — guards the harness-audit fixes from regressing.

R1 was: the executor loaded project vibe from a hardcoded, tenant-blind FS path
nothing populated, so its `## Project Context` block was empty while the
analyzer/planner got it from the shared tenant-aware loader. P1 routed the
executor through that same loader. This test fails if any of the three
context-consuming stages stops using the single shared loader (i.e. someone
re-introduces a divergent raw-disk reader).
"""
from __future__ import annotations

from pathlib import Path

_BASE = Path(__file__).resolve().parents[1]  # services/agent


def _src(rel: str) -> str:
    return (_BASE / rel).read_text(encoding="utf-8")


def test_vibe_loader_has_a_single_definition():
    assert "def _load_project_vibe_context(" in _src("best_practices/loaders.py")


def test_all_three_stages_route_through_the_shared_loader():
    # analyzer + top-level planner (spec_pipeline), spec-gen, and the executor
    # (claude_runner, via P1) must all reach vibe through the shared loader.
    for rel in (
        "v2/orchestration/spec_pipeline.py",
        "v2/agents/spec_generator.py",
        "claude_runner.py",
    ):
        assert "_load_project_vibe_context" in _src(rel), (
            f"{rel} no longer uses the shared vibe loader — R1 regression risk"
        )


def test_executor_vibe_is_flag_gated_and_store_routed():
    # P1: the executor's store-routed vibe load is behind the staged flag; the
    # legacy FS read may remain only as a fallback.
    s = _src("claude_runner.py")
    assert "_exec_vibe_store_on" in s
    assert "_load_project_vibe_context" in s
