"""Z-Cost-Now — judge_routing shadow experiment unit tests."""
import importlib

import pytest

jr = importlib.import_module("v2.orchestration.judge_routing")


class TestFire:
    def test_noop_on_first_attempt(self, monkeypatch):
        called = {}
        monkeypatch.setattr(jr, "enabled", lambda: (_ for _ in ()).throw(
            AssertionError("flag must not even be read on attempt 1")))
        monkeypatch.setattr(jr, "_run_shadow_judge",
                            lambda **kw: called.setdefault("ran", True))
        jr.fire(spec_id="s", session_id="x", tenant_id="t", idx=0, attempt_no=1)
        assert "ran" not in called

    def test_noop_when_flag_off(self, monkeypatch):
        called = {}
        monkeypatch.setattr(jr, "enabled", lambda: False)
        monkeypatch.setattr(jr, "_run_shadow_judge",
                            lambda **kw: called.setdefault("ran", True))
        jr.fire(spec_id="s", session_id="x", tenant_id="t", idx=0, attempt_no=2)
        assert "ran" not in called

    def test_never_raises_without_event_loop(self, monkeypatch):
        # fire() offloads via the running loop; in a sync test there is no
        # loop — the helper must swallow that, not crash the kickoff path.
        monkeypatch.setattr(jr, "enabled", lambda: True)
        jr.fire(spec_id="s", session_id="x", tenant_id="t", idx=0, attempt_no=2)

    @pytest.mark.asyncio()
    async def test_fires_on_retry_with_flag_on(self, monkeypatch):
        import asyncio
        ran = asyncio.Event()
        monkeypatch.setattr(jr, "enabled", lambda: True)
        monkeypatch.setattr(
            jr, "_run_shadow_judge",
            lambda **kw: ran.set() if kw["attempt_no"] == 3 else None)
        jr.fire(spec_id="s", session_id="x", tenant_id="t", idx=1, attempt_no=3)
        await asyncio.wait_for(ran.wait(), timeout=5)


class TestShadowJudge:
    def test_verdict_persisted_to_pipeline_events(self, monkeypatch):
        recorded = {}
        monkeypatch.setattr(jr, "_failure_context",
                            lambda spec_id, idx: ("Fix coupon API", "TimeoutError: tool call"))

        import v2.brain as brain
        monkeypatch.setattr(brain, "classify", lambda **kw: {
            "escalate": "no", "confidence": 0.9, "reason": "transient timeout"})

        from observability import pipeline_events
        monkeypatch.setattr(pipeline_events, "record",
                            lambda kind, **kw: recorded.update({"kind": kind, **kw}))

        jr._run_shadow_judge(
            spec_id="spec_1", session_id="sess_1", tenant_id="t1",
            idx=2, attempt_no=2,
        )
        assert recorded["kind"] == "judge_routing_shadow"
        assert recorded["detail"]["judge_escalate"] == "no"
        assert recorded["detail"]["attempt_no"] == 2
        assert recorded["detail"]["had_failure_context"] is True
        assert recorded["stage"] == "retry-escalation"

    def test_judge_failure_never_raises(self, monkeypatch):
        monkeypatch.setattr(jr, "_failure_context", lambda *a: ("", ""))
        import v2.brain as brain
        monkeypatch.setattr(brain, "classify", lambda **kw: (_ for _ in ()).throw(
            RuntimeError("model down")))
        jr._run_shadow_judge(
            spec_id="spec_1", session_id="s", tenant_id="t", idx=0, attempt_no=2)

    def test_empty_verdict_still_recorded(self, monkeypatch):
        recorded = {}
        monkeypatch.setattr(jr, "_failure_context", lambda *a: ("", ""))
        import v2.brain as brain
        monkeypatch.setattr(brain, "classify", lambda **kw: {})
        from observability import pipeline_events
        monkeypatch.setattr(pipeline_events, "record",
                            lambda kind, **kw: recorded.update({"kind": kind, **kw}))
        jr._run_shadow_judge(
            spec_id="spec_1", session_id="s", tenant_id="t", idx=0, attempt_no=4)
        assert recorded["detail"]["judge_escalate"] == ""
        assert recorded["detail"]["had_failure_context"] is False


class TestFailureContext:
    def test_reads_title_and_failed_milestone_error(self, monkeypatch):
        from v2 import spec as spec_mod
        monkeypatch.setattr(spec_mod, "list_todos_for_spec", lambda *_: [
            {"id": "td_1", "idx": 0, "data": {"title": "Build coupon UI"}},
        ])
        monkeypatch.setattr(spec_mod, "list_milestones_for_todo", lambda *_: [
            {"status": "complete", "data": {}},
            {"status": "failed", "data": {"error": "exec_verify: red test stayed red"}},
        ])
        title, failure = jr._failure_context("spec_1", 0)
        assert title == "Build coupon UI"
        assert "red test" in failure

    def test_db_failure_returns_empty(self, monkeypatch):
        from v2 import spec as spec_mod
        monkeypatch.setattr(spec_mod, "list_todos_for_spec",
                            lambda *_: (_ for _ in ()).throw(RuntimeError("db")))
        assert jr._failure_context("spec_x", 0) == ("", "")
