"""test_acceptance_persist — SQUAD_LINE_AUDIT Subsystem 5 #4.

"Acceptance criteria computed-then-discarded on the live v2 path (enforce only
in legacy v1). Persist verdicts + port the enforce branch."

On v2, _shadow_acceptance computed the per-todo acceptance verdict and only
PRINTED it — so a "completed" spec that missed its own design acceptance
criteria never reflected it. This:
  1. PERSISTS the verdict on the todo (data.acceptance_verdict) so it's durable
     + inspectable + actionable (was thrown away).
  2. PORTS the v1 enforce to v2: a still-clean `completed` spec with any UNMET
     persisted verdict downgrades to `partial_success` — gated by
     feature-acceptance-gate (default OFF → no-op). Fix-before-flip.

Part 4 (final) of the activating-proof work. Source/AST assertions.
"""
import ast
import pathlib

_AGENT = pathlib.Path(__file__).resolve().parents[1]
_V2 = (_AGENT / "v2" / "orchestration" / "spec_pipeline_v2.py").read_text()


def _fn(name: str) -> str:
    for node in ast.walk(ast.parse(_V2)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return ast.get_source_segment(_V2, node)
    raise AssertionError(f"{name} not found")


# ── 1. persist (stop discarding) ─────────────────────────────────────────────
def test_shadow_acceptance_persists_the_verdict():
    body = _fn("_shadow_acceptance")
    assert "update_todo" in body
    # The verdict is persisted on the todo (2026-09-30: co-persisted with the
    # high-confidence stub_verdict via a merged data payload).
    assert '"acceptance_verdict": verdict' in body
    assert "_ut(_todo_id, data=_todo_data)" in body
