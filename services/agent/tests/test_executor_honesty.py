"""Phase 3 executor honesty invariants block — flag-gated, suffix-zone.

Guarantees:
- Default OFF → empty string → an untouched deploy is a behavioural no-op.
- ON → the positive-recipe honesty block, ONLY for task_type=="execution"
  (never analysis/planning).
- Per-tenant flag supported (routes through flags.is_on("executor_honesty")).
- Never raises on a flag-store hiccup (fails closed to "").
- Byte-stable (same bytes every call) so the injected suffix keeps cache.
"""
import pytest

import flags
from v2.agents import unified


@pytest.fixture
def flag(monkeypatch):
    state = {"on": False}
    monkeypatch.setattr(
        flags,
        "is_on",
        lambda key, **kw: state["on"] if key == "executor_honesty" else False,
    )
    return state


def test_default_off_is_noop(flag):
    flag["on"] = False
    assert unified._executor_honesty_block("execution") == ""
    assert unified._executor_honesty_block("execution", tenant_id="t1") == ""


def test_on_injects_block_for_execution_only(flag):
    flag["on"] = True
    block = unified._executor_honesty_block("execution")
    assert block == unified._EXECUTOR_HONESTY_BLOCK
    low = block.lower()
    # 1. PR-state invariant (Codex): no delta → no forced PR.
    assert "empty pr" in low or "nothing committed" in low
    assert "already exists" in low
    # 2. Truthful checklist (Devin): no fabrication / weakening / fake success.
    assert "fabricate" in low
    assert "escalate" in low
    # 3. Never modify a test to pass (Devin): failing test is the spec.
    assert "failing test is the specification" in low
    assert "fix the code" in low


def test_not_for_analysis_or_planning(flag):
    flag["on"] = True
    for stage in ("analysis", "planning", "discovery", "classification", "routing", ""):
        assert unified._executor_honesty_block(stage) == ""


def test_per_tenant_flag_is_honoured(monkeypatch):
    # ON only for tenant "vip"; OFF for everyone else and for the global check.
    def _is_on(key, *, tenant_id=None, user_id=None, default=False):
        if key != "executor_honesty":
            return False
        return tenant_id == "vip"

    monkeypatch.setattr(flags, "is_on", _is_on)
    assert unified._executor_honesty_block("execution", tenant_id="vip") == unified._EXECUTOR_HONESTY_BLOCK
    assert unified._executor_honesty_block("execution", tenant_id="other") == ""
    assert unified._executor_honesty_block("execution") == ""


def test_byte_stable(flag):
    flag["on"] = True
    a = unified._executor_honesty_block("execution")
    b = unified._executor_honesty_block("execution")
    assert a == b and a.encode("utf-8") == b.encode("utf-8")


def test_never_raises_on_flag_error(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("flag store down")

    monkeypatch.setattr(flags, "is_on", boom)
    # Must swallow and behave as OFF, never propagate.
    assert unified._executor_honesty_block("execution") == ""


def test_source_pin_block_appended_in_assembly():
    # The block must be wired into the system-prompt assembly in the suffix
    # zone. Guards a refactor dropping the injection seam.
    import inspect
    src = inspect.getsource(unified)
    assert "_honesty_block = _executor_honesty_block(task_type, tenant_id)" in src
    assert "system += _honesty_block" in src
    # when on, it must RECONCILE the base prompt's contradictory Hard Rule 4 in
    # place (adversarial-review fix), not just append into a contradiction.
    assert '"4. Do NOT stop investigation early."' in src


def test_test_edit_exception_scoped_to_wrong_tests():
    # A failing Squad-generated oracle test that is itself wrong must be fixable,
    # else the executor thrashes on correct code (adversarial-review finding 1).
    assert "demonstrably wrong" in unified._EXECUTOR_HONESTY_BLOCK.lower()
