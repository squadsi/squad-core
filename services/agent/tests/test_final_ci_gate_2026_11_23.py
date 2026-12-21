"""sq-final-ci-gate (owner 2026-11-23 15:06 UTC): «المفروض متل من قبل اذا انفتح ال pr وفي ci ينفحص اذا لا بيعطي نجاح».

Once the PRs are open: a repo whose CI runs on the PR → the final waits for that CI (green → ✅; red → Squad's CI
repair first, then one honest line; 45-min cap for all repos → one honest line); no CI → «✅ خلص» at once. Squad's own
journeys / build never gate the final and never post a chat follow-up — unless they found a real code bug Squad fixed.
"""
import asyncio
import base64

import pytest

from v2 import owner_minimal as om
from v2.orchestration import final_ci_gate as fcg
from v2.orchestration import final_no_wait as fnw
from v2.orchestration import result_settle as rs
from v2.orchestration import success_gate as sg

PR1 = "https://github.com/Acme/acmeapp/pull/143"
PR2 = "https://github.com/Acme/sso/pull/61"
CHORES = ("شو لازم تعمل", "What you need to do", "المطلوب منك", "اقرا بالـPR")
INTERNALS = ("CodeBuild", "journey", "رحلة", "sandbox", "spec_", "البناء")


@pytest.fixture(autouse=True)
def _sq_why_draft_legacy(monkeypatch):
    """sq-why-draft 2026-11-24: these pin the behaviour before final-ready-only (default on now)."""


@pytest.fixture(autouse=True)
def _flags(monkeypatch):
    monkeypatch.setattr(om, "lang_dialect", lambda session, lang="": ("ar", "levantine"))
    monkeypatch.setattr(__import__("v2.owner_final", fromlist=["_"]), "repos_without_pr", lambda sid, prs: [])
    monkeypatch.setattr(sg, "no_ci_grace_s", lambda: 600)
    fnw._running.clear()


class Store:
    def __init__(self, an=None):
        self.spec = {"id": "spec_1", "tenant_id": "t1", "session_id": "s1", "started_at": "2026-11-23 15:10:00",
                     "state": "completed", "analysis": dict(an or {})}

    def get(self, _sid):
        return self.spec

    def update(self, _sid, analysis=None, **_kw):
        self.spec["analysis"] = {**self.spec["analysis"], **(analysis or {})}

    @property
    def an(self):
        return self.spec["analysis"]

    @property
    def st(self):
        return self.an.get(fnw.KEY) or {}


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


@pytest.fixture
def chat(monkeypatch):
    """Every gate send: (text, allowed-as-final?)."""
    out = []

    async def fake_send(rec, msg, send, *, spec=None, where="success_gate"):
        out.append((msg, om._kind.get() == om.FINAL, where))
    monkeypatch.setattr(sg, "_send", fake_send)
    return out


def _modes(m):
    return lambda url: {"mode": m[url], "state": "", "presence": ""}


def _early(st, monkeypatch, modes, sent):
    monkeypatch.setattr(fcg, "classify_sync", _modes(modes))

    async def send(m):
        sent.append(m)
    return _run(fnw.send_early(spec_id="spec_1", session={"tenant_id": "t1", "id": "s1", "phone": "U1"},
                               results=[{"pr_url": u} for u in modes], send=send, get_spec=st.get,
                               update_spec=st.update, claim=_claims(), phone="U1", channel="slack", chat_id="D1"))


def _ci(state, **kw):
    return {"state": state, "failing": [], "pending": [], "passed": [], "head": "abc", "pr_state": "open",
            "merged": False, **kw}


def _fetch(states):
    async def fetch(url):
        return _ci(states[url]) if isinstance(states[url], str) else states[url]
    return fetch


def _tick(st, states, now, chat_claim=None):
    return _run(fcg.tick("spec_1", fetch=_fetch(states), get_spec=st.get, update_spec=st.update,
                         claim=chat_claim or _claims(), now=now))


# ── «has CI?» — the success gate's rule since fix #8a ────────────────────
def _gh(*, runs=(), statuses=(), workflows=None, base="newversion"):
    wf = workflows or {}

    def get(url, hdr):
        if url.endswith("/pulls/7"):
            return {"head": {"sha": "abc", "ref": "squadcode/x"}, "base": {"ref": base}}
        if "/check-runs" in url:
            return {"check_runs": list(runs)}
        if url.endswith("/status"):
            return {"statuses": list(statuses)}
        if "/contents/.github/workflows?" in url:
            return [{"name": n, "url": "wf/" + n} for n in wf]
        if url.startswith("wf/"):
            return {"content": base64.b64encode(wf[url[3:]].encode()).decode()}
        return {}
    return get


@pytest.fixture
def nocache():
    from agent.ci import ci_presence as cip
    cip._CACHE.clear()
    yield
    cip._CACHE.clear()


URL7 = "https://github.com/Acme/sso/pull/7"


def test_classify_no_workflows_is_no_ci(nocache):
    assert fcg.classify_sync(URL7, token_for=lambda r: "t", http_get=_gh())["mode"] == fcg.NONE


def test_classify_ci_not_on_the_pr_base_is_no_ci(nocache):
    wf = {"ci.yml": "on:\n  pull_request:\n    branches: [main, master]\njobs: {}\n"}
    out = fcg.classify_sync(URL7, token_for=lambda r: "t", http_get=_gh(workflows=wf, base="newversion"))
    assert out["mode"] == fcg.NONE and out["presence"] == "not_on_base"


def test_classify_workflow_that_runs_on_the_base_is_ci_before_any_check_exists(nocache):
    wf = {"ci.yml": "on:\n  pull_request:\n    branches: [newversion]\njobs: {}\n"}
    assert fcg.classify_sync(URL7, token_for=lambda r: "t", http_get=_gh(workflows=wf))["mode"] == fcg.CI


def test_classify_checks_on_the_head_are_ci_but_squads_own_are_not(nocache):
    own = [{"name": "SquadCode contracts", "status": "completed", "conclusion": "neutral"}]
    assert fcg.classify_sync(URL7, token_for=lambda r: "t", http_get=_gh(runs=own))["mode"] == fcg.NONE
    run = [{"name": "build", "status": "in_progress"}]
    assert fcg.classify_sync(URL7, token_for=lambda r: "t", http_get=_gh(runs=run))["mode"] == fcg.CI


def test_classify_unreadable_github_is_unknown(nocache):
    assert fcg.classify_sync(URL7, token_for=lambda r: "")["mode"] == fcg.UNKNOWN


GATE = {"status": "awaiting_ci", "positive": False, "reasons": ["awaiting_ci"], "lang": "ar", "phone": "U1",
        "channel": "slack", "chat_id": "D1", "failing": [], "prs": [{"url": PR1, "project_id": "p1", "verdict": "pending"}]}


def _box():
    return {"msg": "*x*", "gate": GATE, "unverified": False, "critic": False, "lang": "ar", "surface": "page",
            "tail": [], "tenant_id": "t1", "prs": [PR1]}


def test_dispatch_without_early_final_arms_on_ci_instead_of_sending(monkeypatch, chat):
    st = Store({sg.GATE_KEY: GATE})
    monkeypatch.setattr(fcg, "classify_sync", _modes({PR1: fcg.CI}))
    monkeypatch.setattr(om, "divert", lambda *a, **k: True)
    monkeypatch.setattr(sg, "fetch_ci", _fetch({PR1: "pending"}))
    delivered = []

    async def deliver(*a, **kw):
        delivered.append(1)
    monkeypatch.setattr(rs, "_deliver", deliver)

    async def send(m):
        delivered.append(m)
    _run(rs.dispatch(_box(), spec_id="spec_1", session={"tenant_id": "t1"}, send=send, get_spec=st.get,
                     update_spec=st.update))
    assert delivered == [] and fcg.waiting(st.st) and chat == []


# ── red CI → Squad's repair first, then ONE honest line ───────────────────
def test_red_ci_waits_for_the_repair_then_one_honest_line(monkeypatch, chat):
    st, sent = Store(), []
    _early(st, monkeypatch, {PR1: fcg.CI, PR2: fcg.NONE}, sent)
    t0 = st.st["ci_wait"]["started_at"]
    st.st["finalize_done_at"] = t0 + 30
    st.update("spec_1", analysis={sg.GATE_KEY: {"status": sg.AWAITING_CI, "phone": "U1"}})
    assert _tick(st, {PR1: "red"}, t0 + 400) == "pending"       # the gate has not seen the red yet
    st.update("spec_1", analysis={sg.GATE_KEY: {"status": sg.AUTOFIX_RUNNING, "phone": "U1"},
                                  "ci_red_autofix": {"attempts": {PR1: 1}}})
    assert _tick(st, {PR1: "red"}, t0 + 600) == "pending" and chat == []   # the repair runs
    st.update("spec_1", analysis={sg.GATE_KEY: {"status": sg.CI_RED, "phone": "U1"}})
    assert _tick(st, {PR1: "red"}, t0 + 1500) == "sent"
    text, final, _w = chat[0]
    lines = text.splitlines()
    assert final and lines[0] == "⚠️ خلص بس بدّه مراجعة" and lines[1:3] == [f"• {PR1}", f"• {PR2}"]
    assert lines[3] == "فحص الـCI فاشل بعد ما Squad حاول يصلّحه لحاله (acmeapp#143)" and len(lines) == 4
    assert not any(c in text for c in CHORES + INTERNALS)


# ── the 45-minute cap: every repo, honest per state ─────────────────────
def test_cap_reports_each_repo_honestly(monkeypatch, chat):
    st, sent = Store(), []
    _early(st, monkeypatch, {PR1: fcg.CI, PR2: fcg.CI}, sent)
    t0 = st.st["ci_wait"]["started_at"]
    st.st["finalize_done_at"] = t0
    assert _tick(st, {PR1: "green", PR2: "pending"}, t0 + 2000) == "pending"
    assert _tick(st, {PR1: "green", PR2: "pending"}, t0 + 2701) == "sent"
    lines = chat[0][0].splitlines()
    assert lines[:3] == ["⚠️ خلص بس بدّه مراجعة", f"• {PR1}", f"• {PR2}"]
    assert lines[3] == "⏳ الـCI لسا شغّال بعد 45 دقيقة (sso#61) — النتيجة بتنزل عالـPR"


def test_crashed_finalize_never_blocks_forever(monkeypatch, chat):
    st, sent = Store(), []
    _early(st, monkeypatch, {PR1: fcg.CI}, sent)
    t0 = st.st["ci_wait"]["started_at"]
    assert _tick(st, {PR1: "green"}, t0 + 2700 + 901) == "sent"


def test_english_owner():
    t = fcg.final_text([PR1], {PR1: fcg.RED}, lang="en", tried=False)
    assert t.splitlines() == ["⚠️ Done — needs your review", f"• {PR1}", "The CI check fails (acmeapp#143)"]


# ── journeys / Squad's build never post; only a real code bug Squad fixed ──
def _sent_final(st):
    st.update("spec_1", analysis={fnw.KEY: {**st.st, "run": fnw.run_key(st.spec), "final_at": 1.0,
                                            "finalize_done_at": 2.0, "prs": [PR1], "held_at_send": False},
                                  sg.GATE_KEY: {"status": "verified", "phone": "U1"}})


def test_journey_failure_never_posts_a_chat_followup(monkeypatch, chat):
    st = Store()
    _sent_final(st)
    st.update("spec_1", analysis={"journey": {"status": "failed", "rows": [{"ok": False}]},
                                  "sg_blocker:journey_failed": {"kind": "journey_failed"}})
    monkeypatch.setattr(fnw, "real_hold", lambda an, prs: (True, ["journey_failed"]))
    assert _run(fnw.followup("spec_1", get_spec=st.get, update_spec=st.update, claim=_claims(),
                             session={})) == "same"
    assert chat == [] and st.st["followup"] == "same"


def test_squad_build_red_never_posts(monkeypatch, chat):
    st = Store()
    _sent_final(st)
    st.st["builds"] = {"p1": {"state": "done", "verdict": "red"}}
    monkeypatch.setattr(fnw, "real_hold", lambda an, prs: (True, ["build_red"]))
    assert _run(fnw.followup("spec_1", get_spec=st.get, update_spec=st.update, claim=_claims(), session={})) == "same"
    assert chat == []


def test_journey_after_hook_line_is_never_a_final(monkeypatch, chat):
    st = Store()
    _sent_final(st)
    st.update("spec_1", analysis={rs.KEY: {"sent_at": 1.0}, "journey": {"status": "failed"}})
    diverted = []
    monkeypatch.setattr(om, "divert", lambda spec, text, where="chat", **kw: diverted.append(where) or True)
    monkeypatch.setattr(fnw, "real_hold", lambda an, prs: (True, ["journey_failed"]))
    _run(rs.after_journey("spec_1", {"status": "failed", "rows": []}, {"phone": "U1", "lang": "ar"},
                          get_spec=st.get))
    assert chat == [] and diverted == ["journey"]      # the journey line goes to the PR, never the chat


def test_a_real_code_bug_squad_fixed_gets_one_line(monkeypatch, chat):
    st = Store()
    _sent_final(st)
    st.update("spec_1", analysis={"journey": {"status": "passed", "self_repair": {"rounds": 1, "actions": [
        {"kind": "code_repair", "ok": True, "pr": PR1, "sha": "9f1e2d3"}]}}})
    claim = _claims()
    assert _run(fnw.followup("spec_1", get_spec=st.get, update_spec=st.update, claim=claim, session={})) == "sent"
    assert chat == [("🔧 تحديث: فحص Squad لقى غلط بالكود وصلّحه عالـPR (acmeapp#143)", True, "final_followup")]
    assert _run(fnw.followup("spec_1", get_spec=st.get, update_spec=st.update, claim=claim, session={})) == ""


def test_failed_code_repair_is_not_news():
    an = {"journey": {"self_repair": {"actions": [{"kind": "code_repair", "ok": False, "pr": PR1}]}}}
    assert fcg.code_fix_prs(an, [PR1]) == []


# ── sweep / flag / wiring ────────────────────────────────────────────────
def test_sweep_ticks_an_armed_final():
    st = Store({fnw.KEY: {"run": "r", "ci_wait": {"started_at": 1.0, "deadline": 2.0}, "finalize_done_at": 1.0}})
    called = []

    async def tick(sid, **kw):
        called.append(sid)
        return "sent"
    out = _run(fnw.sweep_once(fetch_rows=lambda: [{"id": "spec_1"}], get_spec=st.get, ci_tick=tick, now=10.0))
    assert called == ["spec_1"] and out["ci_finals"] == 1 and out["followups"] == 0


def test_wiring():
    import inspect

    from v2.orchestration import spec_pipeline_v2 as sp
    src = inspect.getsource(sp)
    assert "phone=phone, channel=channel, chat_id=chat_id)   # code done + PRs open" in src
    assert "final_ci_gate" in inspect.getsource(rs.dispatch)
    assert "final_ci_gate" in inspect.getsource(sg.on_check_run)
