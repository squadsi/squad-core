"""sq-final-no-wait (owner 2026-11-23 09:25 UTC): «Why do tasks hang when the work finishes?!».

spec_0190094a (tenant_aa43): last code step pushed 09:10:40; finalize waited on Squad's CodeBuild build proof (6 min)
before opening the PRs, ran route checks (~70 s per PR), a contract repair round (4 min), the whole-spec route check
(80 s), built the final at 09:24:24 and result_settle HELD it behind the running journey (10-min cap). spec_4133228d:
code done 02:39:52, final forced 03:13:24. the short final goes out when the PRs are open, the build
proof runs after finalize, every post-code stage is bounded, ONE follow-up line only when the verdict changes, and the
final never carries an owner chore («شو لازم تعمل: اقرا بالـPR ليش لسا مسودة»).
"""
import asyncio
import inspect
import time
from datetime import datetime, timezone

import pytest

from v2 import owner_minimal as om
from v2.orchestration import final_no_wait as fnw
from v2.orchestration import result_settle as rs

NOW_ISO = datetime.now(timezone.utc).isoformat()
PR1 = "https://github.com/Acme/acmeapp/pull/143"
PR2 = "https://github.com/Acme/acmev1/pull/153"
GATE = {"status": "ci_red", "positive": False, "reasons": ["ci_red"], "lang": "ar", "phone": "user_5a",
        "channel": "slack", "chat_id": "D0B2", "failing": [],
        "prs": [{"url": PR1, "project_id": "p1", "verdict": "red"}, {"url": PR2, "project_id": "p2", "verdict": "none"}]}
CHORES = ("شو لازم تعمل", "What you need to do", "المطلوب منك", "اقرا بالـPR ليش لسا مسودة")


@pytest.fixture(autouse=True)
def _sq_why_draft_legacy(monkeypatch):
    """sq-why-draft 2026-11-24: these pin the behaviour before final-ready-only (default on now)."""


@pytest.fixture(autouse=True)
def _flags(monkeypatch):
    monkeypatch.setattr(om, "lang_dialect", lambda session, lang="": ("ar", "levantine"))
    monkeypatch.setattr(__import__("v2.owner_final", fromlist=["_"]), "repos_without_pr", lambda sid, prs: [])
    fnw._running.clear()


class Store:
    def __init__(self, an):
        self.spec = {"id": "spec_1", "tenant_id": "t1", "session_id": "s1", "analysis": an}

    def get(self, _sid):
        return self.spec

    def update(self, _sid, analysis=None, **_kw):
        self.spec["analysis"] = {**self.spec["analysis"], **(analysis or {})}

    @property
    def an(self):
        return self.spec["analysis"]


def _run(c):
    return asyncio.run(c)


def _claims():
    seen = set()

    def claim(k, ttl):
        if k in seen:
            return False
        seen.add(k)
        return True
    return claim


# ── the owner chore line is gone ─────────────────────────────────────────
@pytest.mark.parametrize("kinds", [["blocked"], ["journey_failed"], ["ci_red", "journey_running"], ["contract_mismatch"],
                                   ["needs_migration"], ["repair_failed"]])
@pytest.mark.parametrize("lang,dialect", [("ar", "levantine"), ("ar", "msa"), ("en", ""), ("tr", ""), ("de", "")])
def test_final_status_line_is_never_a_task(kinds, lang, dialect):
    line = om.action_line(kinds, lang, dialect)
    assert line and not any(c in line for c in CHORES)
    msg = om.final_message([PR1], held=True, reason_kinds=kinds, lang=lang, dialect=dialect)
    assert not any(c in msg for c in CHORES)


def test_other_reason_is_an_honest_status_not_read_the_pr():
    assert fnw.status_line(["blocked"], "ar", "levantine") == "لسا مسودة — السبب بالـPR"
    assert om.action_line(["journey_running", "awaiting_ci"], "ar") == ""


def test_compose_final_running_check_is_a_status_not_needs_review(monkeypatch):
    monkeypatch.setattr(om, "held_state", lambda an, prs, rec=None: (True, ["journey_running"]))
    text = om.compose_final({"id": "spec_1", "analysis": {}}, {"unverified": False}, {"tenant_id": "t1"}, prs=[PR1])
    lines = text.splitlines()
    assert lines[0] == "✅ خلص" and f"• {PR1}" in lines
    assert lines[-1] == "الفحوصات لسا شغّالة — النتيجة بتنزل عالـPR"
    assert not any(c in text for c in CHORES)


# ── the early final: at PRs-open, once ───────────────────────────────────
def test_early_message_is_short_and_honest():
    msg = fnw.early_message([PR1, PR2, PR1], lang="ar", dialect="levantine")
    lines = msg.splitlines()
    assert lines[0] == "✅ خلص" and lines[1:3] == [f"• {PR1}", f"• {PR2}"] and len(lines) == 4
    assert "لسا شغّالة" in lines[3] and not any(c in msg for c in CHORES)
    en = fnw.early_message([PR1], lang="en")
    assert en.startswith("✅ Done") and "still running" in en
    assert fnw.early_message([PR1], lang="ar", dialect="msa").startswith("✅ اكتمل")


# ── dispatch at the end of finalize: never a hold ────────────────────────
def _box():
    return {"msg": "*⚠️ x*", "gate": GATE, "unverified": True, "critic": False, "lang": "ar", "surface": "page",
            "tail": [], "tenant_id": "t1", "prs": [PR1, PR2]}


def test_dispatch_after_early_final_sends_nothing_and_puts_card_on_pr(monkeypatch):
    st = Store({"journey": {"status": "running", "at": NOW_ISO}, "success_gate": GATE,
                fnw.KEY: {"final_at": time.time() - 30, "prs": [PR1, PR2], "held_at_send": False}})
    diverted, sent = [], []
    monkeypatch.setattr(om, "divert", lambda spec, text, where="chat", **kw: diverted.append(where))
    monkeypatch.setattr(fnw, "start_builds", lambda sid, tid="": True)

    async def send(m):
        sent.append(m)
    state = _run(rs.dispatch(_box(), spec_id="spec_1", session={}, send=send, get_spec=st.get, update_spec=st.update))
    assert state == "sent" and sent == [] and diverted == ["result"]
    assert st.an[rs.KEY]["sent_at"] and st.an[rs.KEY]["early"] is True
    assert st.an[fnw.KEY]["finalize_done_at"]


# ── one follow-up line, only when the verdict changed ────────────────────
def _sent(extra=None, held_at_send=False):
    an = {"success_gate": GATE, fnw.KEY: {"final_at": time.time() - 600, "finalize_done_at": time.time() - 500,
                                          "prs": [PR1, PR2], "held_at_send": held_at_send}}
    an.update(extra or {})
    return Store(an)


def test_followup_waits_while_a_check_runs():
    st = _sent({"journey": {"status": "running", "at": NOW_ISO}})
    assert _run(fnw.followup("spec_1", get_spec=st.get, update_spec=st.update, claim=_claims())) == "pending"


def test_followup_same_verdict_sends_nothing(monkeypatch):
    st = _sent()
    monkeypatch.setattr(fnw, "real_hold", lambda an, prs: (False, []))
    sent = []

    async def _send(g, text, send, **kw):
        sent.append(text)
    monkeypatch.setattr("v2.orchestration.success_gate._send", _send)
    assert _run(fnw.followup("spec_1", get_spec=st.get, update_spec=st.update, claim=_claims(), session={})) == "same"
    assert sent == [] and st.an[fnw.KEY]["followup"] == "same"


def test_followup_waits_for_finalize_to_end():
    st = _sent()
    st.an[fnw.KEY].pop("finalize_done_at")
    assert _run(fnw.followup("spec_1", get_spec=st.get, update_spec=st.update, claim=_claims())) == ""


# ── the build proof leaves finalize ──────────────────────────────────────
def test_deferred_build_is_pending_then_runs_after_finalize():
    st = Store({"success_gate": GATE})
    assert fnw.defer_build("spec_1", "p1", get_spec=st.get, update_spec=st.update)
    assert fnw.builds_pending(st.an) == ["p1"] and "build" in rs.pending(st.an)
    proved, regated, after = [], [], []

    async def prove(sid, url, pid, tenant_id=""):
        proved.append((pid, url))
        return {"verdict": "green", "why": ""}

    async def regate(sid):
        regated.append(sid)

    async def aft(sid):
        after.append(sid)
    out = _run(fnw.run_builds("spec_1", prove=prove, regate=regate, get_spec=st.get, update_spec=st.update, after=aft))
    assert proved == [("p1", PR1)] and regated == ["spec_1"] and after == ["spec_1"] and out["p1"]["verdict"] == "green"
    assert st.an[fnw.KEY]["builds"]["p1"]["state"] == "done" and fnw.builds_pending(st.an) == []


def test_build_timeout_is_bounded_and_recorded(monkeypatch):
    monkeypatch.setattr(fnw, "budget_s", lambda stage: 0.05)
    st = Store({"success_gate": GATE})
    fnw.defer_build("spec_1", "p1", get_spec=st.get, update_spec=st.update)
    recorded = []
    monkeypatch.setattr("v2.orchestration.success_gate.record_build", lambda s, p, v: recorded.append(v))

    async def prove(sid, url, pid, tenant_id=""):
        await asyncio.sleep(5)

    async def noop(sid):
        pass
    _run(fnw.run_builds("spec_1", prove=prove, regate=noop, get_spec=st.get, update_spec=st.update, after=noop))
    assert recorded == ["timeout"] and st.an[fnw.KEY]["builds"]["p1"]["why"] == "timeout"


def test_merged_pr_gets_no_fake_build_verdict(monkeypatch):
    st = Store({"success_gate": GATE})
    fnw.defer_build("spec_1", "p1", get_spec=st.get, update_spec=st.update)
    recorded = []
    monkeypatch.setattr("v2.orchestration.success_gate.record_build", lambda s, p, v: recorded.append(v))

    async def prove(sid, url, pid, tenant_id=""):
        return {"verdict": "", "why": "pr_merged"}     # spec_a52cb12c: acmev1#154 merged before the build ran

    async def noop(sid):
        pass
    _run(fnw.run_builds("spec_1", prove=prove, regate=noop, get_spec=st.get, update_spec=st.update, after=noop))
    assert recorded == [] and st.an[fnw.KEY]["builds"]["p1"]["state"] == "done"


def test_finalize_done_starts_the_deferred_builds():
    st = Store({fnw.KEY: {"builds": {"p1": {"state": "queued", "at": time.time()}}}})
    started = []
    fnw.finalize_done("spec_1", "t1", get_spec=st.get, update_spec=st.update, start=lambda s, t: started.append(s))
    assert started == ["spec_1"] and st.an[fnw.KEY]["finalize_done_at"]


def test_sweep_restarts_a_build_orphaned_by_a_worker_restart():
    old = time.time() - 900
    st = Store({fnw.KEY: {"finalize_done_at": old, "final_at": old,
                          "builds": {"p1": {"state": "queued", "at": old, "tries": 0}}}})
    started = []
    out = _run(fnw.sweep_once(fetch_rows=lambda: [{"id": "spec_1"}], get_spec=st.get,
                              start=lambda s, t: started.append(s) or True))
    assert started == ["spec_1"] and out["rekicked"] == 1
    st.an[fnw.KEY]["builds"]["p1"]["tries"] = 2      # two tries → no more restarts
    started.clear()
    _run(fnw.sweep_once(fetch_rows=lambda: [{"id": "spec_1"}], get_spec=st.get,
                        start=lambda s, t: started.append(s) or True))
    assert started == []


# ── every post-code stage is bounded ─────────────────────────────────────
def test_bounded_returns_default_on_timeout(monkeypatch):
    monkeypatch.setattr(fnw, "budget_s", lambda stage: 0.05)

    async def slow():
        await asyncio.sleep(5)
        return "late"
    t0 = time.monotonic()
    assert _run(fnw.bounded("route_check", slow(), default="dflt")) == "dflt"
    assert time.monotonic() - t0 < 2


def test_finalize_wiring():
    from v2.orchestration import spec_pipeline_v2 as sp
    src = inspect.getsource(sp._finalize_per_todo_pipeline_v2_body)
    assert src.index(".defer_at_finalize(") < src.index("_lheavy_run_preflight(")
    assert src.index("asyncio.gather(") < src.index(".send_early(") < src.index("_rcs.dispatch(")
    for stage in ("route_check", "xspec_repair", "contract_status", "reproduce", "redgreen_drain", "success_gate"):
        assert f'.bounded("{stage}"' in src, stage
    from v2.orchestration import finalize_contracts as fc
    assert '.bounded("zero_contract"' in inspect.getsource(fc.zero_contract_route_pass)


def test_zero_contract_pass_is_bounded(monkeypatch):
    from v2.orchestration import finalize_contracts as fc
    monkeypatch.setattr(fnw, "budget_s", lambda stage: 0.05)

    async def slow(**kw):
        await asyncio.sleep(5)
    monkeypatch.setattr(fc, "_zero_contract_route_pass", slow)
    assert _run(fc.zero_contract_route_pass(session={}, spec_id="spec_1")) is None
