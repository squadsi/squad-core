"""
engine.py — Pre-Analysis Reasoning Engine.

Orchestrates the 5-step diagnostic process BEFORE the agent starts reading code:

  Step 1: CLASSIFY — what kind of problem? what domain? what sensitivity?
  Step 2: MAP — which code layers are involved?
  Step 3: TRACE — follow the execution chain from entry point
  Step 4: DECIDE — do we need to ask the user, or can we proceed?
  Step 5: PREPARE — build the context package for the analysis agent

Returns a ReasoningResult that the agent uses to:
  - Know exactly where to start reading
  - Have the full chain of files to examine
  - Understand the problem type and what to look for
  - Ask the right question if context is missing

Cost per task: ~$0.003 (one LLM call for classification, rest is search)
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field

from v2.reasoning.architecture_mapper import ArchitectureMap, map_architecture
from v2.reasoning.chain_tracer import ExecutionChain, trace_chain
from v2.reasoning.problem_classifier import ProblemClassification, classify_problem
from v2.reasoning.smart_questions import ClarificationDecision, decide_clarification


@dataclass
class ReasoningResult:
    # Outputs
    classification: ProblemClassification = field(default_factory=ProblemClassification)
    architecture: ArchitectureMap = field(default_factory=ArchitectureMap)
    chain: ExecutionChain = field(default_factory=lambda: ExecutionChain(entry_point=""))
    clarification: ClarificationDecision = field(default_factory=lambda: ClarificationDecision(should_ask=False))

    # Agent instructions
    entry_point: str = ""               # first file to read
    read_order: list[str] = field(default_factory=list)  # optimal file reading order
    search_terms: list[str] = field(default_factory=list) # pre-expanded search terms
    context_for_agent: str = ""         # structured context injected into agent prompt

    # Metadata
    reasoning_time_ms: int = 0
    steps_completed: list[str] = field(default_factory=list)


def reason(
    task_text: str,
    project_id: str,
    tenant_id: str = None,
    user_language: str = "en",
    user_is_technical: bool = False,
) -> ReasoningResult:
    """
    Run the full diagnostic reasoning pipeline.
    Returns everything the analysis agent needs to start smart.
    """
    start = time.time()
    result = ReasoningResult()

    # ── Step 1: Classify the problem ──
    try:
        project_context = _load_project_context(project_id, tenant_id)
        result.classification = classify_problem(task_text, project_context)
        result.steps_completed.append("classify")
        print(f"[reasoning] Classified: type={result.classification.problem_type}, "
              f"domain={result.classification.domain}, "
              f"sensitivity={result.classification.sensitivity}, "
              f"confidence={result.classification.confidence}", flush=True)
    except Exception as e:
        print(f"[reasoning] Classification failed: {e}", flush=True)

    # ── Step 2: Map to architecture ──
    try:
        result.architecture = map_architecture(result.classification, project_id, tenant_id)
        result.steps_completed.append("map")
        print(f"[reasoning] Architecture: {result.architecture.total_files_found} files, "
              f"entry={result.architecture.entry_point}, "
              f"chain={result.architecture.chain_summary}", flush=True)
    except Exception as e:
        print(f"[reasoning] Architecture mapping failed: {e}", flush=True)

    # ── Step 3: Trace the execution chain ──
    if result.architecture.entry_point:
        try:
            result.chain = trace_chain(result.architecture.entry_point, project_id)
            result.steps_completed.append("trace")
            print(f"[reasoning] Chain: {len(result.chain.nodes)} nodes, "
                  f"apis={result.chain.api_endpoints}, "
                  f"tables={result.chain.db_tables}", flush=True)
        except Exception as e:
            print(f"[reasoning] Chain tracing failed: {e}", flush=True)

    # ── Step 4: Decide — ask or proceed? ──
    try:
        result.clarification = decide_clarification(
            result.classification,
            result.architecture,
            user_language,
            user_is_technical,
        )
        result.steps_completed.append("decide")
    except Exception as e:
        print(f"[reasoning] Clarification decision failed: {e}", flush=True)

    # ── Step 5: Prepare agent context ──
    result.entry_point = (
        result.chain.entry_point or
        result.architecture.entry_point or
        ""
    )
    result.read_order = (
        result.chain.read_order if result.chain.read_order
        else [f.file_path for f in result.architecture.backend[:5]]
    )
    result.search_terms = list(result.classification.keywords)
    result.context_for_agent = _build_agent_context(result)
    result.steps_completed.append("prepare")

    result.reasoning_time_ms = int((time.time() - start) * 1000)
    print(f"[reasoning] Complete in {result.reasoning_time_ms}ms, "
          f"steps={result.steps_completed}", flush=True)

    return result


def _load_project_context(project_id: str, tenant_id: str = None) -> str:
    """Load CLAUDE.md for project context."""
    try:
        from workspace.store import read_file
        return read_file(tenant_id or "", "project", project_id, "CLAUDE.md")
    except Exception:
        return ""


def _build_agent_context(result: ReasoningResult) -> str:
    """
    Build structured context that gets injected into the agent's system prompt.
    This is the reasoning engine's output — tells the agent exactly where to look.
    """
    lines = []
    cls = result.classification
    arch = result.architecture
    chain = result.chain

    lines.append("## Pre-Analysis Intelligence")
    lines.append("")

    # Problem understanding
    lines.append(f"**Problem Type:** {cls.problem_type}")
    lines.append(f"**Domain:** {cls.domain}")
    lines.append(f"**Sensitivity:** {cls.sensitivity} (fix belongs in {cls.sensitivity})")
    if cls.symptoms:
        lines.append(f"**Symptoms:** {', '.join(cls.symptoms[:3])}")
    if cls.reasoning:
        lines.append(f"**Reasoning:** {cls.reasoning}")
    lines.append("")

    # Where to start
    if result.entry_point:
        lines.append(f"**Start reading:** `{result.entry_point}`")
    if result.read_order:
        lines.append("**Read in this order:**")
        for i, fp in enumerate(result.read_order[:8], 1):
            lines.append(f"  {i}. `{fp}`")
    lines.append("")

    # Architecture chain
    if arch.chain_summary:
        lines.append(f"**Architecture chain:** {arch.chain_summary}")
    if chain and chain.api_endpoints:
        lines.append(f"**API endpoints:** {', '.join(chain.api_endpoints[:5])}")
    if chain and chain.db_tables:
        lines.append(f"**Database tables:** {', '.join(chain.db_tables[:5])}")
    lines.append("")

    # Search hints
    if cls.keywords:
        lines.append(f"**Search these terms:** {', '.join(cls.keywords[:8])}")
    lines.append("")

    # Instructions
    lines.append("**Instructions:**")
    if cls.sensitivity == "backend":
        lines.append("- The bug is in the BACKEND. Frontend just displays the result.")
        lines.append("- Find the calculation/logic function, not the UI component.")
    elif cls.sensitivity == "frontend":
        lines.append("- This is a FRONTEND issue. Check components and rendering logic.")
    lines.append("- Read the entry point file FIRST, then trace its dependencies.")
    lines.append("- Search for the domain-specific terms above if the entry point doesn't reveal the bug.")
    lines.append("- Show the FULL chain: where data comes from → how it's processed → where it goes.")

    return "\n".join(lines)
