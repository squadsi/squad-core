"""Per-spec randomized A/B seam for the convergence experiment.

Mirrors siel_measure: deterministic per-spec arm (stable across a spec's
stages), experiment flag gates it, best-effort spine event, never raises.
"""
import hashlib

from v2.orchestration import convergence_measure as cm


def test_measure_flag_default_off(monkeypatch):
    assert cm.measure_enabled() is False
    # arm is 'off' for everyone when the experiment is off
    assert cm.arm_for_key("any-session") == "off"


def test_arm_is_deterministic_and_stable(monkeypatch):
    # same key → same arm, always (a spec never switches arms mid-flight)
    for key in ("sess-1", "sess-2", "8b368c25-818d", "x"):
        a = cm.arm_for_key(key)
        assert a in ("on", "off")
        assert all(cm.arm_for_key(key) == a for _ in range(5))


def test_empty_key_is_off(monkeypatch):
    assert cm.arm_for_key("") == "off"


def test_convergence_active_rollout_flag(monkeypatch):
    import flags
    monkeypatch.setattr(flags, "is_on", lambda key, **kw: key == "convergence_discipline")
    assert cm.convergence_active(session_id="x", tenant_id="t", stage="analysis") is True
    monkeypatch.setattr(flags, "is_on", lambda key, **kw: False)
    assert cm.convergence_active(session_id="x", tenant_id="t", stage="analysis") is False


def test_never_raises(monkeypatch):
    # even if the spine emit path blows up, active must return a bool
    import observability.pipeline_events as pe
    monkeypatch.setattr(pe, "record", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    assert cm.convergence_active(session_id="sess", stage="planning") in (True, False)
