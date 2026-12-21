"""test_no_hardcoded_max_tokens_regression — 2026-05-26 / 2026-06-01.

Source-level lint: any hardcoded `max_tokens=<int>` kwarg in production
code must be present in the explicit allowlist below. New hardcodes
fail CI — author must replace with `model_out_limit(model)`.

── 2026-06-01: founder hard rule ──
"Maximize max_tokens to the model's true ceiling." A reasoning model
(DeepSeek v4-flash/reasoner) emits a long internal thinking trail
before the JSON answer; small caps (300–500) truncate mid-thinking
with `finish_reason=length` and no answer ever emerges. The brain
then falls back through the chain — wasted Bedrock round-trips per
call, customer-visible "still working" spam, audit LLMs returning
nothing and the wrong project list inferred from empty signals.

So every LLM call resolves its stage's model first, then passes
`max_tokens=model_out_limit(model)`. The model writes only what it
needs and stops itself when done — billing is on emitted tokens, not
the cap. No exceptions except V1 paths (frozen by
[[feedback_never_touch_v1]]).

Why source-level: per [[feedback_ruff_and_pytest_before_push]] —
source-text checks are immune to CI's sys.modules pollution and catch
F821/I001-class drift that runtime tests miss. We use AST to skip
strings + comments so the rule only flags real keyword arguments.

History of regressions this rule would have caught:
  - cross_project_audit (2026-06-01): max_tokens=400 truncated
    deepseek-v4-flash mid-thinking → 3× parse_failure_prose rows →
    haiku fallback invented missing projects → revise spec hallucinated
    extra projects the user said to remove (spec_6dcb8d3399904253).
  - discovery: max_tokens=5000 truncated submit_discovery_report at
    char 13755 → empty_report → vague spec (spec_0dc2c4cc, 2026-05-26)
  - spec_gen: max_tokens=4000 truncated multi-project Arabic spec
    mid-JSON (2026-05-05 incident)
  - planner: max_tokens=8192 in session_orchestrator (tier-1 fix)
  - surgeon: max_tokens=8192 in pipeline/surgeon.py (tier-1 fix)

Don't lower the bar to silence the rule. If you're tempted to add a
new entry to the allowlist, the answer is almost always: use
model_out_limit(model) instead.
"""
from __future__ import annotations

import ast
import pathlib

# Files / dirs the lint does NOT inspect.
EXCLUDE_DIRS = (
    "tests/",          # test fixtures use arbitrary max_tokens values
    "scripts/",        # one-off benchmarks
    "eval/",           # evaluator fixtures
    "alembic/",        # migrations
    "__pycache__/",
    ".venv/",
)

# Every legitimate hardcoded `max_tokens=N` kwarg in production code,
# keyed by (path_relative_to_agent_root, line, value).
#
# ── 2026-06-01 cleanup ──
# All V2 / atlas / indexer / memory / agent / workspace / main.py call
# sites were migrated to `max_tokens=model_out_limit(<resolved_model>)`.
# Per founder rule "maximize max_tokens to the model's true ceiling" —
# any reasoning model truncated mid-thinking on small caps. New
# hardcodes anywhere outside V1 paths must use model_out_limit().
#
# Only V1 paths remain (per [[feedback_never_touch_v1]]).
ALLOWED_HARDCODES: dict[tuple[str, int], dict[str, str]] = {
    # ── V1 maintenance-mode (per [[feedback_never_touch_v1]]) ──
    # Touching V1 risks breaking emergency rollback bit-for-bit.
    ("agent/cross_project.py", 31): {"value": "2048", "reason": "V1 — never_touch_v1"},
    # ── Gate-1 validation budget (over-forcing audit F2, 2026-06-10) ──
    # gate-1 runs through brain.classify whose default is
    # BRAIN_MAX_TOKENS=400 — too small for a reasoning model (DeepSeek
    # validation p1) whose thinking eats the budget before the 8-field
    # JSON lands. 1200 is a FIXED gate budget, not a per-model output
    # cap, so model_out_limit(model) is the wrong tool here.
    ("v2/gates.py", 270): {"value": "1200", "reason": "gate-1 validation JSON budget — reasoning-model thinking + 8-field JSON; not a model output cap"},
    # ── /po P0 audit budgets (PRODUCT_OWNER_PLAN.md B4, 2026-07-02) ──
    # DELIBERATE small caps: the audit's cost ceiling is the feature.
    # model_out_limit(model) would hand the decompose/judge calls the
    # model's full output window — the opposite of a budget.
    ("v2/po_audit.py", 210): {"value": "6000", "reason": "po_audit decompose budget — reasoning-model headroom + JSON list; not a model output cap"},
    ("v2/po_audit.py", 238): {"value": "2500", "reason": "po_audit judge budget — reasoning-model headroom + one JSON verdict; not a model output cap"},
    # ── drop-tier verification budget (detector→decider, 2026-07-04) ──
    # DELIBERATE small cap: drop_verify returns one short JSON verdict
    # (which candidate todos to actually drop). model_out_limit(model)
    # would hand it the model's full output window — the opposite of intent.
    # Re-pinned 2026-09-15: coverage-resolution logging + inventory-id writes shifted these two calls.
    # Re-pinned 2026-10-15: the additive ungrounded-clarify guard (+15 lines in _run_discovery_phase) shifted them again.
    # Re-pinned 2026-10-15: the spec-gen stall-guard wraps (+ lines in the funnel) shifted them again.
    # Re-pinned 2026-10-16: the graphify grounding wiring in _run_discovery_phase (+127 lines) shifted them again.
    # Re-pinned 2026-10-21: the diagnosis no-defect conclusion sink in _run_bug_diagnosis (+4 lines) shifted them.
    # Re-pinned 2026-10-21: manual-steps all-manual close gates (+2 before them) shifted them again.
    ("v2/orchestration/spec_orchestrator.py", 4466): {"value": "500", "reason": "drop_verify short JSON verdict — deliberate small cap, not a model output cap"},
    ("v2/orchestration/spec_orchestrator.py", 4501): {"value": "600", "reason": "intent judge (coverage+ambiguity) — short JSON verdict; deliberate small cap, not a model output cap"},
    # ── discovery scout digest budget (A+++ 3.2, 2026-07-19) ──
    # DELIBERATE small cap: the ≤2000-token digest IS the scout tool's
    # context-isolation contract — model_out_limit(model) would let the
    # digest balloon back into the discovery context, defeating the tool.
    ("v2/agents/discovery/scout.py", 433): {"value": "2000", "reason": "scout digest budget — the ≤2000-token digest is the context-isolation contract; deliberate small cap, not a model output cap"},
    # ── judge-routing shadow verdict budget (Z-Cost-Now, 2026-07-21) ──
    ("v2/orchestration/judge_routing.py", 97): {"value": "200", "reason": "escalation judge (shadow) — 3-field JSON verdict; deliberate small cap, not a model output cap"},
}


def _collect_hardcodes(root: pathlib.Path) -> list[tuple[str, int, int]]:
    """Walk every .py under root (excluding EXCLUDE_DIRS) and return
    every `max_tokens=<int>` kwarg in a Call node. AST-based so we
    skip strings/comments cleanly."""
    found: list[tuple[str, int, int]] = []
    for f in sorted(root.rglob("*.py")):
        rel = str(f.relative_to(root))
        if any(rel.startswith(d) or f"/{d}" in f"/{rel}" for d in EXCLUDE_DIRS):
            continue
        try:
            src = f.read_text()
            tree = ast.parse(src, filename=rel)
        except (SyntaxError, UnicodeDecodeError):
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            for kw in node.keywords:
                if kw.arg != "max_tokens":
                    continue
                if isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, int):
                    found.append((rel, kw.lineno, kw.value.value))
    return sorted(found)
