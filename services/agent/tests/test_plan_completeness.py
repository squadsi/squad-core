"""P1.4 plan-completeness block — flag-gated, suffix-zone, PLANNING only.

Guarantees:
- Default OFF → empty string → an untouched deploy is a behavioural no-op.
- ON → the positive-recipe completeness block, ONLY for planning.
- Never raises on a flag-store hiccup (fails closed to "").
- Byte-stable (same bytes every call) so the injected suffix keeps cache.
"""
import pytest

import flags
from v2.agents import unified
from v2.orchestration import plan_completeness_measure as pcm


@pytest.fixture
def flag(monkeypatch):
    # Exercise the ROLLOUT path (per-tenant `plan_completeness` flag): force the
    # experiment OFF so completeness_active falls back to is_on, which we stub.
    monkeypatch.setattr(pcm, "measure_enabled", lambda: False)
    state = {"on": False}
    monkeypatch.setattr(flags, "is_on", lambda key, **kw: state["on"] if key == "plan_completeness" else False)
    return state


def test_default_off_is_noop(flag):
    flag["on"] = False
    assert unified._plan_completeness_block("planning") == ""


def test_on_injects_block_for_planning_only(flag):
    flag["on"] = True
    block = unified._plan_completeness_block("planning")
    assert block == unified._PLAN_COMPLETENESS_BLOCK
    # It is about enumerating edit sites up front to avoid a re-plan.
    assert "files_to_modify" in block
    assert "re-plan" in block.lower()
    assert "acceptance criteria" in block.lower()


def test_only_planning_stage(flag):
    flag["on"] = True
    for stage in ("analysis", "execution", "discovery", "classification", ""):
        assert unified._plan_completeness_block(stage) == ""


def test_byte_stable(flag):
    flag["on"] = True
    a = unified._plan_completeness_block("planning")
    b = unified._plan_completeness_block("planning")
    assert a == b and a.encode("utf-8") == b.encode("utf-8")


def test_never_raises_on_flag_error(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("flag store down")
    monkeypatch.setattr(flags, "is_on", boom)
    assert unified._plan_completeness_block("planning") == ""


def test_measure_arm_is_deterministic_and_independent(monkeypatch):
    # In experiment mode the arm is a stable per-spec split, and it must be
    # INDEPENDENT of the convergence arm (different salt) so the two experiments
    # do not confound. Empty key is always 'off'.
    monkeypatch.setattr(pcm, "measure_enabled", lambda: True)
    assert pcm.arm_for_key("") == "off"
    sid = "session-abc-123"
    assert pcm.arm_for_key(sid) == pcm.arm_for_key(sid)  # deterministic
    # Salted → not merely the raw-session hash. Find at least one session whose
    # completeness arm differs from the unsalted parity (proves the salt bites).
    import hashlib
    differs = False
    for i in range(50):
        k = f"s{i}"
        unsalted = "on" if (hashlib.sha256(k.encode()).digest()[0] & 1) else "off"
        if pcm.arm_for_key(k) != unsalted:
            differs = True
            break
    assert differs, "salt has no effect — arms would confound with convergence"


def test_measure_disabled_arm_is_off(monkeypatch):
    monkeypatch.setattr(pcm, "measure_enabled", lambda: False)
    assert pcm.arm_for_key("session-abc-123") == "off"


def test_source_pin_block_appended():
    # The block must be wired into the system-prompt assembly (planning suffix)
    # and routed through the measure seam (session_id threaded for the per-spec
    # A/B). Guards a refactor that silently drops either seam.
    import inspect
    src = inspect.getsource(unified)
    assert "system += _completeness_block" in src
    assert "_plan_completeness_block(" in src
    assert "session_id=session_id" in src
    # routed through the measure module, not a bare flag read
    assert "plan_completeness_measure" in src
