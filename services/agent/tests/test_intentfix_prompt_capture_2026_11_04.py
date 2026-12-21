"""intentfix F7 (2026-11-04): full prompts + responses of spec_gen / revise / discovery brief /
planner are captured (redacted, zlib+base64) into llm_decisions (kind='prompt_capture'),
loadable by id, pruned after SQ_PROMPT_CAPTURE_RETENTION_D days; best-effort and never
blocking; prompt-capture off = nothing written. Synthetic fixtures only.
"""
from __future__ import annotations

import asyncio
import json
import random
import string

import pytest

from v2 import prompt_capture as pc


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.delenv("SQ_PROMPT_CAPTURE_RETENTION_D", raising=False)


class _FakeDB:
    """In-memory llm_decisions for the capture rows (insert/select/delete by the SQL shapes used)."""

    def __init__(self):
        self.rows = []

    def insert(self, args):
        sid, tid, kind, task_type, model, provider, preview, raw, dec = args
        rid = len(self.rows) + 1
        self.rows.append({"id": rid, "session_id": sid, "tenant_id": tid, "kind": kind, "task_type": task_type,
                          "model": model, "provider": provider, "prompt_preview": preview, "response_raw": raw,
                          "decision": json.loads(dec), "created_at": "2026-11-04T10:00:00+00:00"})
        return rid

    def fetch_one(self, sql, args):
        rid, kind = args[0], args[1]
        tid = args[2] if len(args) > 2 else None
        for r in self.rows:
            if r["id"] == rid and r["kind"] == kind and (tid is None or r["tenant_id"] == tid):
                return dict(r)
        return None


def _long(n):
    rnd = random.Random(7)
    return "".join(rnd.choice(string.ascii_letters + " ") for _ in range(n))


def test_encode_decode_roundtrip_and_cap():
    payload = {"kind": "spec_gen", "system": "SYS", "user": "سلام " * 50, "response": "R", "tool_args": [{"a": 1}]}
    dec = pc.encode(payload)
    assert pc.decode(dec) == payload and pc.decode(json.dumps(dec)) == payload and not dec["truncated"]
    big = {"user": _long(1_500_000), "system": "S"}
    d2 = pc.encode(big, max_z=50_000)
    assert d2["z_bytes"] <= 50_000 and d2["truncated"]
    back = pc.decode(d2)
    assert back["system"] == "S" and "[truncated by prompt_capture]" in back["user"]
    assert pc.decode({"nope": 1}) == {} and pc.decode("not json") == {}


def test_revise_kind_detection():
    assert pc.revise_kind("add a widget") == "spec_gen"
    assert pc.revise_kind("orig\n\nCURRENT DRAFT SPEC — you are REVISING this plan\nUser feedback on the full spec: x") \
        == "revise"
    assert pc.revise_kind("orig\n\nRevise ONLY this todo:\n- t\nUser feedback: y") == "revise"


def test_capture_sync_and_load_by_id_tenant_scoped():
    db = _FakeDB()
    rid = pc.capture("spec_gen", tenant_id="t1", session_id="s1", system="SYSTEM PROMPT",
                     user="FULL USER PROMPT " * 300, response="[raw]", tool_args={"todos": [{"d": "x"}]},
                     model="m1", meta={"ok": True}, sync=True, writer=db.insert)
    assert rid == 1
    row = db.rows[0]
    assert row["kind"] == "prompt_capture" and row["task_type"] == "spec_gen" and row["tenant_id"] == "t1"
    assert "FULL USER PROMPT" not in row["prompt_preview"] and row["decision"]["z_bytes"] < 400 * 1024
    got = pc.load(rid, tenant_id="t1", fetch=db.fetch_one)
    assert got["user"] == "FULL USER PROMPT " * 300 and got["system"] == "SYSTEM PROMPT"
    assert got["tool_args"] == {"todos": [{"d": "x"}]} and got["kind"] == "spec_gen" and got["meta"] == {"ok": True}
    assert pc.load(rid, tenant_id="other", fetch=db.fetch_one) is None          # tenant scoped
    assert pc.load(rid, fetch=db.fetch_one)["id"] == 1


def test_secrets_redacted_before_compression():
    db = _FakeDB()
    secret = "AKIA" + "ABCDEFGHIJKLMNOP"
    pc.capture("planner", tenant_id="t1", user=f"use key {secret} please", sync=True, writer=db.insert)
    got = pc.load(1, fetch=db.fetch_one)
    assert secret not in got["user"]


def test_capture_async_path_runs_off_thread():
    done = []
    pc.capture("spec_gen", user="x", writer=lambda a: done.append(a) or 1)     # background thread
    pc._pool.shutdown(wait=True)
    pc._pool = None
    assert len(done) == 1 and done[0][3] == "spec_gen"


def test_capture_never_raises_sync_writer_error():
    def _boom(args):
        raise RuntimeError("db down")
    assert pc.capture("spec_gen", user="x", sync=True, writer=_boom) is None


def test_spec_gen_seam_kinds(monkeypatch):
    seen = []
    monkeypatch.setattr(pc, "capture", lambda kind, **kw: seen.append((kind, kw)))
    res = {"raw": "", "ok": True, "model": "m", "in_tokens": 5}
    pc.capture_spec_gen(system="S", user="U", result=res, tool_args=[{"intent": "i"}], message="add x",
                        session_id="s", tenant_id="t")
    pc.capture_spec_gen(system="S", user="U2", result=res, tool_args=None,
                        message="orig\n\nCURRENT DRAFT SPEC — ...\nUser feedback on the full spec: no", tenant_id="t")
    assert [k for k, _ in seen] == ["spec_gen", "revise"]
    assert seen[0][1]["tool_args"] == [{"intent": "i"}] and seen[0][1]["user"] == "U" and seen[0][1]["system"] == "S"


def test_agentic_seam_planning_only_with_submit_args(monkeypatch):
    seen = []
    monkeypatch.setattr(pc, "capture", lambda kind, **kw: seen.append((kind, kw)))
    msgs = [{"role": "system", "content": "SYS"}, {"role": "user", "content": "PLAN THIS"},
            {"role": "assistant", "tool_calls": [{"function": {"name": "read_file", "arguments": "{}"}},
                                                 {"function": {"name": "submit_plan", "arguments": "{\"files\":[1]}"}}]}]
    pc.capture_agentic(task_type="analysis", system="SYS", task="T", final_text="x", messages=msgs)
    assert seen == []
    pc.capture_agentic(task_type="planning", system="SYS", task="PLAN THIS", final_text="OK", messages=msgs,
                       model="m", session_id="s", tenant_id="t")
    kind, kw = seen[0]
    assert kind == "planner" and kw["user"] == "PLAN THIS" and kw["system"] == "SYS"
    assert kw["tool_args"] == [{"name": "submit_plan", "arguments": "{\"files\":[1]}"}]


def test_brief_wrapper_captures_every_call_and_passes_through(monkeypatch):
    seen = []
    monkeypatch.setattr(pc, "capture", lambda kind, **kw: seen.append((kind, kw)))
    inner = lambda system, prompt: {"problem": "p", "phases": [1]}     # noqa: E731
    w = pc.wrap_brief_llm(inner, tenant_id="t1", ref="ini_x")
    assert w("BRIEF_SYS", "REQUEST (data) ...") == {"problem": "p", "phases": [1]}
    assert seen[0][0] == "discovery_brief" and seen[0][1]["user"] == "REQUEST (data) ..."
    assert seen[0][1]["tenant_id"] == "t1" and seen[0][1]["meta"]["initiative"] == "ini_x"


def test_brief_wrapper_through_draft_brief(monkeypatch):
    from initiatives import discovery_research as R
    seen = []
    monkeypatch.setattr(pc, "capture", lambda kind, **kw: seen.append((kind, kw)))
    calls = []

    def fake(system, prompt):
        calls.append(prompt)
        return {}
    w = pc.wrap_brief_llm(fake, tenant_id="t1", ref="ini_y")
    b, errs = asyncio.run(R.draft_brief(llm=w, name="Demo", texts=["make the widget work"], intent={},
                                        matrix=[], inv=[], lang="en", note=""))
    assert len(seen) == len(calls) >= 1 and seen[0][1]["system"] == R.BRIEF_SYSTEM


def test_prune_batches_and_cron_hook(monkeypatch):
    sqls = []
    counts = iter([5000, 120])

    def ex(sql, args):
        sqls.append((sql, args))
        return next(counts)
    assert pc.prune(execute=ex) == 5120
    assert sqls[0][1] == ("prompt_capture", 30, 5000) and "kind = %s" in sqls[0][0]
    monkeypatch.setenv("SQ_PROMPT_CAPTURE_RETENTION_D", "7")
    assert pc.prune(execute=lambda s, a: sqls.append(a) or 0) == 0 and sqls[-1][1] == 7
    assert pc.prune_for_cron(execute=lambda s, a: 0) == {}
    assert pc.prune_for_cron(execute=lambda s, a: 3) == {"prompt_capture_pruned": 3}

    def boom(s, a):
        raise RuntimeError("no db")
    assert pc.prune(execute=boom) == 0


def test_cleanup_cron_result_unchanged_when_nothing_to_prune(monkeypatch):
    import job_queue.cron_lock as cl
    from chat import maintenance, repo
    monkeypatch.setattr(cl, "try_acquire_cron_lock", lambda *a, **k: True)
    monkeypatch.setattr(repo, "cleanup", lambda: {"expired": 0, "deleted": 0})
    monkeypatch.setattr(pc, "prune", lambda **k: 0)
    assert asyncio.run(maintenance.cleanup_ui_actions({})) == {"expired": 0, "deleted": 0}
    monkeypatch.setattr(pc, "prune", lambda **k: 4)
    assert asyncio.run(maintenance.cleanup_ui_actions({}))["prompt_capture_pruned"] == 4
