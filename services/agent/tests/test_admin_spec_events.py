"""Debug-trace classifier for the per-spec events endpoint. The pure `_classify`
turns one CloudWatch line into a {kind, stage, summary} trace event (or drops it);
this pins the high-signal set so the /ops2 trace never silently loses a gate/redo/
recovery event. All samples are real-shaped log lines from the pipeline.
"""
from api.admin_spec_events import _classify, _clean


def _k(msg):
    r = _classify(_clean(msg))
    return (r["kind"], r["stage"]) if r else None


def test_contract_gate_and_redo():
    assert _k('{"layer":"producer_completeness","outcome":"redo","todo_idx":0,'
              '"event":"contract_enforcement_outcome"}') == ("gate", "contract")
    assert _k('{"event":"producer_completeness_redo","missing":["POST /Users/activatet/{userId}"],'
              '"attempt_no":2,"todo_idx":0}') == ("redo", "contract")


def test_intended_new_and_recovery_signals():
    assert _k('{"contract":"c1","reason":"resource_known:users","event":"contract_intended_new"}') == ("gate", "spec-gen")
    assert _k('[pipeline-v2] dropped poisoned conversation before retry — attempt 2 produced 0 files') == ("recovery", "execution")


def test_executor_telemetry_and_retry():
    assert _k('[atlas.telemetry] stage=executor spec=s todo=todo_e0 project=p rounds=8 '
              'atlas_tool_calls=0 read_file_calls=6 write_file_calls=1') == ("exec", "execution")
    assert _k('[pipeline-v2] DAG-parallel todo 1/4 attempt 3/3 exhausted (sid=x)') == ("retry", "execution")


def test_verify_and_cancel():
    assert _k('[redgreen] shadow skip: checkout gone at ...proj todo=0') == ("verify", "verify")
    assert _k('[cancel] HALTING — session=x state=cancelled') == ("cancel", "control")


def test_low_signal_lines_dropped():
    assert _classify(_clean("some heartbeat log line")) is None
    assert _classify(_clean('{"event":"progress_heartbeat","level":"info"}')) is None


def test_redo_summary_carries_missing_route():
    r = _classify(_clean('{"event":"producer_completeness_redo","missing":["POST /Users/activatet/{userId}"],'
                         '"attempt_no":2}'))
    assert r and "POST /Users/activatet/{userId}" in r["summary"] and "attempt 2" in r["summary"]
