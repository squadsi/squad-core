"""test_terminal_failure — P0 single-source failure attribution.

The ledger reads ONLY pipeline_events(kind='failure_cause').detail->>'cause'.
record_terminal_failure is the one funnel every terminal writer calls so real
causes stop bucketing as 'unknown'. These pin: it emits the right event+detail,
maps the cause→owner, is loud on an unmapped cause, and never raises.
"""
import observability.pipeline_events as pe
import observability.terminal_failure as tf


def _capture(monkeypatch):
    calls = []
    monkeypatch.setattr(pe, "record", lambda **kw: calls.append(kw))
    return calls


def test_emits_failure_cause_with_owner(monkeypatch):
    calls = _capture(monkeypatch)
    tf.record_terminal_failure(
        spec_id="spec_1", cause="stalled", stage="recovery",
        session_id="sess", human="stuck past deadline")
    assert len(calls) == 1
    c = calls[0]
    assert c["kind"] == "failure_cause" and c["ok"] is False
    assert c["spec_id"] == "spec_1" and c["stage"] == "recovery"
    d = c["detail"]
    assert d["cause"] == "stalled"
    assert d["owner"] == "worker" and d["klass"] == "infra"   # from CAUSE_OWNER
    assert d["human"] == "stuck past deadline"


def test_zombie_sweep_maps_to_janitor(monkeypatch):
    calls = _capture(monkeypatch)
    tf.record_terminal_failure(spec_id="s", cause="zombie_sweep", stage="recovery")
    assert calls[0]["detail"]["owner"] == "janitor"


def test_unmapped_cause_still_emits_but_warns(monkeypatch):
    calls = _capture(monkeypatch)
    warned = []
    monkeypatch.setattr(tf._log, "warning", lambda *a, **k: warned.append(a))
    tf.record_terminal_failure(spec_id="s", cause="totally_new_cause", stage="x")
    assert len(calls) == 1                       # still recorded (better than dropping)
    assert "owner" not in calls[0]["detail"]      # no owner mapping
    assert warned                                 # but loud (self-attack guard)


def test_noop_on_missing_spec_or_cause(monkeypatch):
    calls = _capture(monkeypatch)
    tf.record_terminal_failure(spec_id="", cause="stalled", stage="recovery")
    tf.record_terminal_failure(spec_id="s", cause="", stage="recovery")
    assert calls == []


def test_never_raises(monkeypatch):
    def boom(**kw):
        raise RuntimeError("db down")
    monkeypatch.setattr(pe, "record", boom)
    tf.record_terminal_failure(spec_id="s", cause="stalled", stage="recovery")  # no raise
