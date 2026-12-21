"""test_reproduce_verify_resurrection — SQUAD_LINE_AUDIT Subsystem 5 #1.

"Reproduce-verify gate DEAD — wrong workspace key (session vs spec id) + runs
AFTER the workspace is cleaned up."

Two independent bugs made the gate a no-op on every run:
  1. WRONG KEY: the probe resolved the checkout via workspace_path(SID, project)
     — but the pool is keyed by SPEC id everywhere it's created (workspace_path's
     own docstring: "Keyed on (spec_id, project_id)"). So has_existing_checkout
     ALWAYS missed → "checkout gone" skip.
  2. RUNS AFTER CLEANUP: "PR done === delete" cleans each project's checkout up
     inside the finalize loop, BEFORE the gate probes it. So even with the right
     key the checkout was already deleted.

Part 2 of the activating-proof work. This makes the gate CORRECT (still
flag-gated OFF — a later PR flips it once the redgreen anchor #3 lands too).

Source/AST assertions — pollution-immune.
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


# ── bug 1: the probe keys the checkout by SPEC id, not SESSION id ────────────
def test_probe_uses_spec_id_not_session_id():
    body = _fn("_rv_probe_blocking")
    # resolves the spec id the same way the rest of finalize does
    assert 'data.get("spec_id")' in body
    assert "workspace_pool.workspace_path(spec_id, project_id)" in body
    # the old session-keyed lookup is gone
    assert "workspace_path(sid, project_id)" not in body


# ── bug 2: cleanup is deferred past the gate when the flag is on ─────────────
def test_cleanup_deferred_until_after_gate_when_enabled():
    body = _fn("_finalize_per_todo_pipeline_v2_body")
    # a defer list + a flag read, defined at function top (guaranteed)
    assert "_deferred_ws_cleanup: list[tuple[str, str]] = []" in body
    assert "_rv_defer_cleanup" in body
    # the in-loop cleanup defers instead of deleting when enabled
    assert "_deferred_ws_cleanup.append((spec_id_for_pool, pid))" in body
    # the drain runs AFTER the gate and BEFORE nothing deletes it early
    i_gate = body.find("_run_reproduce_verify_gate(")
    i_drain = body.find("for _defer_spec, _defer_pid in _deferred_ws_cleanup:")
    assert 0 < i_gate < i_drain, "cleanup must drain AFTER the gate runs"


def test_cleanup_immediate_when_flag_off_is_preserved():
    # flag OFF → the else-branch still cleans up immediately (no behaviour change)
    body = _fn("_finalize_per_todo_pipeline_v2_body")
    assert "if _rv_defer_cleanup:" in body
    seg = body[body.find("if _rv_defer_cleanup:"):]
    seg = seg[:seg.find("\n\n")]
    # cleanup_workspace is now run off the event loop via asyncio.to_thread;
    # verify the immediate-cleanup else-branch still calls it.
    assert "else:" in seg and "_ws_pool.cleanup_workspace" in seg
