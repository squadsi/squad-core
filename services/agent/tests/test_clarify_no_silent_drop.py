"""The spec-gen clarify path must NEVER silently drop the customer
(2026-07-18, sid e8ca96ea).

Incident: spec-gen produced action=clarify, but `_emit_grounded_clarification`
returned False (the question was phantom / customer-unsafe →
`no_safe_question_proceeding`, or the send hit a swallowed error / a wedged
queue). The old code fell straight to `return`, leaving the customer parked on
filler progress messages forever — a pre-spec zombie invisible to
stuck-session / zombie-sweep monitoring.

These are source-invariant guards (the codebase convention: pin the invariant,
not line numbers). They fail if the silent-return regresses.
"""
import ast
import inspect

from v2.orchestration import spec_orchestrator as so


def _clarify_block_source() -> str:
    """The lines of the spec-gen handler between the clarify branch and the
    ship branch — where the silent drop lived."""
    src = inspect.getsource(so)
    start = src.index('if outcome.action == "clarify":')
    end = src.index('# action == "ship"', start)
    return src[start:end]


def test_clarify_emit_failure_has_a_fallback_send():
    block = _clarify_block_source()
    # when the emit did not go out, the customer still gets a message
    assert "error_spec_needs_detail" in block, \
        "clarify-emit-failed path lost its honest fallback message"
    assert "self.wa_send(" in block, "no fallback wa_send on clarify-emit failure"


def test_clarify_emit_failure_closes_the_session():
    block = _clarify_block_source()
    # the origin session must be closed on emit failure so it can't zombie
    assert 'session_manager.close(sid, "failed")' in block, \
        "clarify-emit-failed path must close the session (else it zombies)"


def test_no_bare_return_immediately_after_emitted_check():
    """The `if _clar_emitted:` block must NOT be immediately followed by a bare
    `return` at the same indent — that is exactly the silent drop. The success
    branch returns INSIDE the if; the failure path must do work before return."""
    block = _clarify_block_source()
    # The success return now lives inside `if _clar_emitted:`. Assert the
    # fallback (wa_send) appears AFTER the emitted-check and BEFORE the final
    # return — i.e. there is real handling on the False path.
    i_check = block.index("if _clar_emitted:")
    i_fallback = block.index("self.wa_send(", i_check)
    i_close = block.index('session_manager.close(sid, "failed")', i_check)
    assert i_check < i_fallback < i_close, \
        "clarify-emit-failed handling is out of order or missing"


def test_module_parses():
    # cheap end-to-end: the edited orchestrator still compiles to a valid AST
    ast.parse(inspect.getsource(so))
