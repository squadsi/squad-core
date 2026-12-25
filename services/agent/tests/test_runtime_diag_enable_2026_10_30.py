"""Phase 9 enable (2026-10-30 08:09): the builder memory cap can never yield a false ✅,
partially-fixed runs keep what was verified, and the Ops counters bucket diagnoser runs."""
from __future__ import annotations

import asyncio
import os

from v2 import memory_health as mh
from v2.runtime_diag import engine, report


def test_test_infra_failure_kinds():
    f = engine.test_infra_failure
    assert f({}) == "no_result"
    assert f({"rc": 134, "log_tail": "FATAL ERROR: Reached heap limit Allocation failed - JavaScript heap out of memory"}) == "oom"
    assert f({"rc": 137, "log_tail": "Generating browser application bundles..."}) == "oom"
    assert f({"rc": -9, "log_tail": ""}) == "oom"
    # a real karma result is a verdict, never infra
    assert f({"rc": 1, "summary": {"executed": 1, "failed": 1, "passed": 0}, "log_tail": "Executed 1 of 1 (1 FAILED)"}) == ""
    assert f({"rc": 0, "summary": {"executed": 2, "failed": 0, "passed": 2}, "log_tail": "Executed 2 of 2 SUCCESS"}) == ""


def test_wait_file_returns_early_when_sandbox_died(tmp_path):
    loop = asyncio.new_event_loop()
    try:
        fut = loop.create_future()
        fut.set_result(None)                    # builder /run already returned (e.g. OOM-killed)
        t0 = loop.time()
        res = loop.run_until_complete(engine._wait_file(str(tmp_path / "nope.json"), 60, handle=fut, grace=0.1))
        assert res == {} and loop.time() - t0 < 10
    finally:
        loop.close()


class _OomDiag(engine.Diagnoser):
    """Drives _rounds/_fix_round with a test run that always dies of the memory cap."""

    def __init__(self, tmp, oom_on="before"):
        super().__init__(text="x", repos={}, run_dir=str(tmp), llm_call=self._llm)
        self.calls = 0
        self.oom_on = oom_on
        self.loc = {"root": str(tmp)}
        self.comps, self.leaf, self.calls_ = [], None, []
        os.makedirs(tmp, exist_ok=True)
        with open(os.path.join(tmp, "a.ts"), "w") as fh:
            fh.write("loading = true;\n")
        self.ports = {"karma": 1, "status": 2, "karma2": 3, "status2": 4}
        self.report["framework"] = "angular"

    def _fix_prompt(self, *a, **k):
        return "sys", "user"

    async def _llm(self, system, user):
        self.calls += 1
        return {"fix_edits": [{"file": "a.ts", "find": "loading = true;", "replace": "loading = false;"}],
                "test_file": {"path": "a.repro.spec.ts", "content": "it('x', () => {});"}, "root_cause": "rc"}

    async def _run_test(self, name, tf, edits, ports):
        if name.startswith("before"):
            if self.oom_on == "before":
                return {"rc": 134, "log_tail": "FATAL ERROR: Reached heap limit Allocation failed - JavaScript heap out of memory"}
            return {"rc": 1, "summary": {"executed": 1, "failed": 1, "passed": 0}, "failed": 1, "log_tail": "Executed 1 of 1 (1 FAILED)"}
        return {"rc": 137, "log_tail": "Killed"}

    async def _observe(self, name, edits):  # never reached: no verified round
        raise AssertionError("must not rebuild without a verified fix")


def _run_rounds(d):
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(d._rounds({"confirmed": "view_not_refreshed", "summary": {}, "hypotheses": []}))
    finally:
        loop.close()


def test_oom_on_red_run_is_cause_confirmed_fix_not_verified_without_retries(tmp_path):
    d = _OomDiag(tmp_path / "a", oom_on="before")
    _run_rounds(d)
    assert d.report["outcome"] == "confirmed_fix_unverified"
    assert d.report["test_infra"] == "oom"
    assert d.calls == 1                         # the LLM is not blamed / re-asked for an infra failure
    assert d.report["verification_attempts"][0]["infra"] == "oom"
    rep = {**d.report, "confirmed": "view_not_refreshed", "url": "/p", "observations": {}}
    card = report.customer_card(rep, "en")
    assert "not marked done until a test proves it" in card and "minimal fix is ready" not in card
    blk = report.prompt_block(rep)
    assert "NOT verified" in blk and "VERIFIED in the sandbox" not in blk
    assert report.pr_section(rep) == ""         # no ✅ evidence section
    assert report.compact(rep)["test_infra"] == "oom"


def test_oom_on_green_run_is_also_unverified(tmp_path):
    d = _OomDiag(tmp_path / "b", oom_on="after")
    _run_rounds(d)
    assert d.report["outcome"] == "confirmed_fix_unverified" and d.report["test_infra"] == "oom" and d.calls == 1


def test_partially_fixed_keeps_verified_rounds_and_proceeds_with_them():
    rep = {"outcome": "partially_fixed", "confirmed": "template_scope_missing", "url": "/p", "remaining": "js_error",
           "observations": {"targets": [{"status": 200}], "leaf_text_final": "Title"},
           "hypotheses": [{"cls": "template_scope_missing", "status": "confirmed", "evidence": ["e"]}],
           "root_cause": "rc1", "diff": "--- a\n+++ b\n", "fix_edits": [{"file": "m.ts", "find": "a", "text": "b"}],
           "chain": [{"name": "C", "file": "c.ts", "line": 1}]}
    assert "رح يكمّل على هالسبب" in report.customer_card(rep, "ar")
    assert "ما رح خمّن" not in report.customer_card(rep, "ar")
    assert report.root_cause(rep)["source"] == "reproduced"
    blk = report.prompt_block(rep)
    assert "PARTLY VERIFIED" in blk and "--- a" in blk and "js_error" in blk


def test_ops_counters_bucket_runs(monkeypatch):
    rows = [
        {"outcome": "fixed_verified", "infra": "", "ok": True, "n24": 2, "n14": 5, "last_age_s": 60},
        {"outcome": "confirmed_fix_unverified", "infra": "oom", "ok": True, "n24": 1, "n14": 1, "last_age_s": 30},
        {"outcome": "not_reproduced", "infra": "", "ok": True, "n24": 1, "n14": 3, "last_age_s": 900},
        {"outcome": "data_empty", "infra": "", "ok": True, "n24": 0, "n14": 2, "last_age_s": 9000},
        {"outcome": "", "infra": "", "ok": False, "n24": 1, "n14": 1, "last_age_s": 10},
    ]
    c = mh.runtime_diag_counts(rows)
    assert c["mode"] == "on" and c["last_age_s"] == 10
    assert c["runs"] == {"n24": 5, "n14": 12}
    assert c["confirmed"] == {"n24": 3, "n14": 6} and c["verified"] == {"n24": 2, "n14": 5}
    assert c["asked"] == {"n24": 1, "n14": 5} and c["not_reproduced"] == {"n24": 1, "n14": 3}
    assert c["oom"] == {"n24": 1, "n14": 1} and c["errors"] == {"n24": 1, "n14": 1}


def test_collect_carries_runtime_diag_row():
    def fetch(sql, args):
        if "detail->>'outcome'" in sql:
            return [{"outcome": "not_reproduced", "infra": "", "ok": True, "n24": 1, "n14": 1, "last_age_s": 5}]
        if "FROM specs" in sql:
            return [{"t24": 0, "tdead": 0}]
        return []
    h = mh.collect(fetch)
    assert h["runtime_diag"]["not_reproduced"]["n24"] == 1 and h["runtime_diag"]["asked"]["n24"] == 1


