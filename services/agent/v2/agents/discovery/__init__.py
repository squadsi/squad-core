"""Squad Discovery — read-only multi-project explorer + planner.

Public API:
    DiscoveryAgent  — runs the LLM tool loop, returns a DiscoveryReport
    DiscoveryReport — dataclass returned to the orchestrator
    render_report   — chat-friendly formatter for customer messages

Architecture (see also report_validator.py and tool_gateway.py):
    The LLM may propose. Python must verify. Boundaries (workspace
    membership, project classification, read-evidence for findings)
    are enforced at runtime — not just suggested in the prompt.
"""
from .agent import DiscoveryAgent
from .models import DiscoveryReport
from .renderer import render_report

__all__ = ["DiscoveryAgent", "DiscoveryReport", "render_report"]
