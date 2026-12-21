"""test_terminal_honesty_downgrade — SQUAD_LINE_AUDIT Subsystem 5 #3.

"Terminal state = PR count; empty_completion/schema/contract/redgreen signals
all ignored. Downgrade completed→partial_success on unjustified_empty."

The finalize state ladder derives the spec's terminal state from PR COUNT alone,
so a project that opens a PR but ships NO actual change (and makes no honest
no-change claim) still reads as a clean `completed`. The empty_completion guard
already DETECTS this (unjustified_empty); this wires it into the TERMINAL STATE:
a clean `completed` with an unjustified-empty project is downgraded to
`partial_success` so the customer isn't told "done" when a project did nothing.

Part 1 of the activating-proof work — the SAFE one: it only makes completion
MORE honest (never a false green), so it activates directly (no flag).
"""
import ast
import pathlib

_AGENT = pathlib.Path(__file__).resolve().parents[1]
_V2 = (_AGENT / "v2" / "orchestration" / "spec_pipeline_v2.py").read_text()


# ── the downgrade wiring (AST/source — pollution-immune) ─────────────────────
def test_downgrade_block_exists_and_is_guarded():
    assert 'if _spec_final_state == "completed":' in _V2
    assert "unjustified_empty" in _V2
    # downgrades ONLY to partial_success — never a hard fail, never an upgrade
    dg = _V2[_V2.find("Unjustified-empty downgrade"):]
    dg = dg[:dg.find("session_manager.update")]
    assert '_spec_final_state = "partial_success"' in dg
    assert "empty_completion_guard" in dg


def test_downgrade_runs_after_reproduce_verify_override():
    # completed_unverified (bug-fix-specific) must keep precedence, so the
    # unjustified-empty downgrade runs AFTER the reproduce-verify override and
    # only fires when the state is STILL a clean `completed`.
    i_reproduce = _V2.find("REPRODUCE+VERIFY gate override")
    i_downgrade = _V2.find("Unjustified-empty downgrade")
    i_write = _V2.find("session_manager.update(sid, state=_final_state)")
    assert 0 < i_reproduce < i_downgrade < i_write


def test_downgrade_only_touches_clean_completed():
    dg_i = _V2.find("Unjustified-empty downgrade")
    dg = _V2[dg_i:dg_i + 1600]
    # the ONLY terminal-state assignment in the block is → partial_success
    assert '_spec_final_state = "partial_success"' in dg
    assert '_spec_final_state = "failed"' not in dg
    assert '_spec_final_state = "no_changes_needed"' not in dg
    assert '_spec_final_state = "completed_unverified"' not in dg
    assert '_spec_final_state = "completed"' not in dg  # never upgrades


# ── the signal it keys on (behavioural, pure module) ─────────────────────────
def test_unjustified_empty_contract():
    import pytest
    try:
        from v2.empty_completion_guard import scan
    except Exception as e:  # pragma: no cover
        pytest.skip(f"empty_completion_guard import needs deps: {e}")
    # a SUCCESSFUL milestone with no output + no no-change claim → flagged
    hits = scan([{"ok": True, "project_name": "b2b",
                  "files_changed": [], "diff_per_file": {}}])
    assert any(h["class"] == "unjustified_empty" for h in hits)
    # a milestone that shipped code → not flagged
    assert scan([{"ok": True, "project_name": "v1",
                  "diff_per_file": {"a.cs": "+x"}}]) == []
    # an HONEST no-change claim → not unjustified (it's justified)
    hits2 = scan([{"ok": True, "project_name": "v1", "no_changes": True,
                   "diff_per_file": {}}])
    assert not any(h["class"] == "unjustified_empty" for h in hits2)
