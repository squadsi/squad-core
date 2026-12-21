"""Ask (Q&A) — read-only, guardrailed question answering for /ask.

A clone of the deep-analysis engine (v2/agents/deep_analysis), modified to
ANSWER a workspace member's question in meaningful natural language, with a
guardrail that refuses ("No Comment") off-workspace / secret-revealing /
high-risk questions. The discovery stage AND the deep-analysis engine are
NOT touched; this reuses their safe read-only plumbing and forks the
prompt + report + renderer.

Public surface:
  QAAgent     — the answerer (run() → QAReport)
  QAReport    — validated discovery core + technical block + qa answer
  render_qa   — renders the reply (No Comment | prose answer, secrets masked)
"""
from .agent import QAAgent
from .models import QAReport
from .renderer import render_qa

__all__ = ["QAAgent", "QAReport", "render_qa"]
