"""P1.1/P1.2 convergence discipline block — canary/ops-gated, suffix-zone.

Guarantees:
- Default OFF → empty string → an untouched deploy is a behavioural no-op.
- ON → the positive-recipe convergence block, ONLY for analysis/planning.
- Never raises on a flag-store hiccup.
- Byte-stable (same bytes every call) so the injected suffix keeps cache.
"""
import pytest

import flags
from v2.agents import unified


@pytest.fixture
def flag(monkeypatch):
    state = {"on": False}
    monkeypatch.setattr(flags, "is_on", lambda key, **kw: state["on"] if key == "convergence_discipline" else False)
    return state


def test_default_off_is_noop(flag):
    flag["on"] = False
    assert unified._convergence_discipline_block("analysis") == ""
    assert unified._convergence_discipline_block("planning") == ""


def test_on_injects_block_for_reasoning_stages(flag):
    flag["on"] = True
    for stage in ("analysis", "planning"):
        block = unified._convergence_discipline_block(stage)
        assert block == unified._CONVERGENCE_BLOCK
        # Stop condition is gated on VERIFICATION, not mere plausibility
        # (premature-convergence guard from the adversarial review).
        assert "verified" in block.lower() and "root cause" in block.lower()
        assert "plausible guess is not convergence" in block.lower()
        # re-read ban is scoped to IDENTICAL work, not all re-reads.
        assert "same lines" in block.lower()


def test_only_reasoning_stages(flag):
    flag["on"] = True
    for stage in ("execution", "discovery", "classification", "routing", ""):
        assert unified._convergence_discipline_block(stage) == ""


def test_byte_stable(flag):
    flag["on"] = True
    a = unified._convergence_discipline_block("planning")
    b = unified._convergence_discipline_block("planning")
    assert a == b and a.encode("utf-8") == b.encode("utf-8")


def test_never_raises_on_flag_error(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("flag store down")
    monkeypatch.setattr(flags, "is_on", boom)
    # Must swallow and behave as OFF, never propagate.
    assert unified._convergence_discipline_block("analysis") == ""


def test_source_pin_block_appended_and_resolves_contradiction():
    # The block must be wired into the system-prompt assembly, AND when on it
    # must RESOLVE the base prompt's contradictory Hard Rule 4 in place (else
    # the model gets co-present opposite imperatives). Guards a refactor
    # dropping either seam.
    import inspect
    src = inspect.getsource(unified)
    assert "system += _conv_block" in src
    assert '"4. Do NOT stop investigation early."' in src  # the replace target
    assert ".replace(" in src
