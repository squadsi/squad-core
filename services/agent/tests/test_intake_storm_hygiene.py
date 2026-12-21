"""test_intake_storm_hygiene.py — the three 2026-07-02 incident fixes.

One user, 9 minutes: 3 sessions open concurrently, two spec_gens running
in parallel for one session, and a status question ("where is the pr")
walking a 4-provider generation chain. Each fix is pinned here.
"""
from __future__ import annotations

import inspect

from v2.intake_qrouter import is_status_question, qrouter_mode, status_reply

# ── Fix 3: the status-question classifier ────────────────────────────────


def test_the_incident_message_is_caught():
    assert is_status_question("where is the pr") is True


def test_obvious_status_pings_caught():
    for t in ("where is the PR?", "status?", "is it done?", "pr ready?",
              "وين الـ pr", "شو صار؟", "خلص؟", "any update?"):
        assert is_status_question(t) is True, t


def test_tasks_never_diverted():
    for t in (
        "fix the login bug",
        "where is the pr logic defined? please fix it",   # imperative
        "add trainer page",
        "the endpoint returns 500",
        "https://github.com/x/y please work on this",
        "عند تصدير شهادة إلى ملف PDF الملف يكون اسمه test يجب ان يكون باسم المستخدم",
        "صلح مشكلة تسجيل الدخول",
        "where should we put the new invoice module and how do we "
        "structure it across services?",                  # too long
        "",
    ):
        assert is_status_question(t) is False, t


def test_question_shape_required():
    # status word alone, no question shape → task (conservative)
    assert is_status_question("pr") is False
    assert is_status_question("the pr") is False


def test_flag_off_by_default(monkeypatch):
    monkeypatch.delenv("SQ_INTAKE_QROUTER", raising=False)
    assert qrouter_mode() == "off"
    monkeypatch.setenv("SQ_INTAKE_QROUTER", "shadow")
    assert qrouter_mode() == "shadow"
    monkeypatch.setenv("SQ_INTAKE_QROUTER", "bogus")
    assert qrouter_mode() == "off"


def test_status_reply_always_invites_a_real_task():
    for st in ("executing", "pending_approval", "completed", "failed", "", "x"):
        msg = status_reply(st, "S-ABC123")
        assert "مهمة جديدة" in msg  # a misfire costs one message, not a task


def test_qrouter_gate_wired_before_generation():
    from v2.orchestration import spec_orchestrator as sp
    src = inspect.getsource(sp.SpecOrchestrator.handle_spec_gen_job)
    gate = src.index("is_status_question")
    gen = src.index("generate_spec(")  # the CALL, not the docstring mention
    assert gate < gen, "the gate must run BEFORE any generation work"
    assert 'qrouter_mode() != "off"' in src or "_qr_mode != \"off\"" in src
    assert "non-fatal" in src


# ── Fix 2: per-session spec_gen in-flight lock ───────────────────────────


def _worker_src():
    # job_queue.worker imports arq at module level (worker-only dep, not in
    # the test venv) — read the file instead of importing it.
    import pathlib
    root = pathlib.Path(__file__).resolve().parents[1]
    full = (root / "job_queue" / "worker.py").read_text()
    fn = full.split("async def run_spec_gen", 1)[1]
    return fn.split("\nasync def ", 1)[0]


def test_specgen_lock_pins():
    src = _worker_src()
    assert "specgen_lock:" in src
    assert "nx=True" in src               # atomic acquire
    assert "ex=1800" in src               # self-healing TTL
    assert "fail-open" in src.lower()     # lock plumbing never blocks work
    assert "finally:" in src              # release on every exit path


def test_specgen_lock_skip_notifies_user():
    src = _worker_src()
    skip = src.split("if not _lock_held:", 1)[1].split("except Exception as _lk_err", 1)[0]
    assert "wa_send" in skip
    assert "return" in skip


# ── Fix 1: clarification supersede rule ──────────────────────────────────


def test_open_clarification_supersedes_stale_ones():
    from clarification import state as cstate
    src = inspect.getsource(cstate.open_clarification)
    assert "superseded" in src
    # scoped STRICTLY to the clarify-family state — a clar_ session whose
    # spec progressed to generation/execution must never be touched
    assert "state = 'awaiting_clarification'" in src
    assert "id LIKE 'clar" in src
    # supersede happens before the INSERT of the new session
    assert src.index("UPDATE v2_sessions") < src.index("INSERT INTO v2_sessions")
