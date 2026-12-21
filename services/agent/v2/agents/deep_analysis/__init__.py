"""Deep Analysis — engineering-grade, role-aware codebase analyzer.

A clone of the discovery engine (v2/agents/discovery), modified for deep
technical intelligence. The discovery stage is NOT touched; this reuses
its safe read-only plumbing (tool gateway, parser, validator, tools) and
forks the loop + prompt + report + renderer.

Public surface:
  DeepAnalysisAgent       — the analyzer (run() → DeepAnalysisReport)
  DeepAnalysisReport      — validated discovery core + technical block
  render_deep_analysis    — role-aware renderer (technical/business/plain)
"""
from .agent import DeepAnalysisAgent
from .models import DeepAnalysisReport
from .renderer import render_deep_analysis

__all__ = ["DeepAnalysisAgent", "DeepAnalysisReport", "render_deep_analysis"]
