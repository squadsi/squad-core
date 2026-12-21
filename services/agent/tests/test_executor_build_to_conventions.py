"""The executor must BUILD CORRECTLY — match existing conventions + the real
deliverable — not just make the error go away.

2026-09-11 (spec_d489ce): Squad "fixed" a 404 by adding an endpoint that returned
a raw JSON DB row (not a downloadable certificate FILE), guessed what `{id}` meant,
and shipped it with NO authorization while siblings were protected. The customer's
apology-message and the verification gate are downstream band-aids; the ACTUAL fix
is that the executor's own coding instructions never required it to build to the
existing patterns or the true deliverable. This pins that always-on guidance into
the executor system prompt (not flag-gated).
"""
import os

_AGENT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_CR = os.path.join(_AGENT, "claude_runner.py")


def _src():
    with open(_CR, encoding="utf-8") as f:
        return f.read()


def test_rule_present_in_executor_prompt():
    s = _src()
    assert "Build to what EXISTS and to the REAL deliverable" in s


def test_requires_matching_sibling_return_type():
    s = _src()
    assert "SIBLING" in s
    assert "RETURN TYPE" in s
    assert "file/attachment download vs a response DTO vs a raw entity" in s


def test_requires_auth_parity():
    s = _src()
    assert "AUTH PARITY" in s
    assert "Never ship an unauthenticated endpoint that" in s


def test_requires_true_deliverable_not_minimum():
    s = _src()
    assert 'A "download" delivers the' in s and "FILE/artifact" in s
    assert "Turning a 404 into a 200 that returns the WRONG thing is NOT done" in s


def test_forbids_guessing_id_meaning():
    s = _src()
    assert "Never GUESS the meaning of an id" in s
    assert "resolve" in s and "sibling code resolves it" in s


def test_rule_is_not_flag_gated():
    # The guidance lives in the always-assembled Execution Rules, next to the
    # other unconditional rules — NOT behind the (default-off) _GROUNDING_BLOCK
    # flag. Assert it sits inside the Execution Rules block.
    s = _src()
    i_rules = s.index("## Execution Rules")
    i_rule = s.index("Build to what EXISTS and to the REAL deliverable")
    i_nodelete = s.index("## No-Deletion Rule")
    assert i_rules < i_rule < i_nodelete
