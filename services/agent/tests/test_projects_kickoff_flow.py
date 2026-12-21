"""test_projects_kickoff_flow — the kickoff loop end to end on an in-memory
store: question → challenge → risks → charter v1 → A approval → decision log
active; Jev seams in shadow never change the flow; projects gating."""
from __future__ import annotations

import asyncio

import pytest

from initiatives import approvals, escalation, kickoff, raci, store
from initiatives import kickoff_state as ks

T = "tenant_aca"


class FakeStore:
    def __init__(self, kind="continuation", a_user="u1"):
        self.ini = {"id": "ini_1", "tenant_id": T, "name": "Payments", "kind": kind,
                    "status": "kickoff", "goal": "", "charter_version": 0,
                    "charter_json": {"kickoff": {}, "versions": []}}
        self.users = {"u1": {"id": "u1", "tenant_id": T, "role": "owner", "name": "Alex",
                             "lang": "en"},
                      "u2": {"id": "u2", "tenant_id": T, "role": "reviewer", "name": "Sara",
                             "lang": "en"},
                      "u3": {"id": "u3", "tenant_id": T, "role": "tech_support", "name": "Ali",
                             "lang": "ar"}}
        self.a_user = a_user
        self.decisions = {}
        self.repos = []
        self.next_id = 100

    def get(self, tenant_id, iid):
        assert tenant_id == T
        return dict(self.ini, charter_json={**self.ini["charter_json"]})

    def save_kickoff(self, tenant_id, iid, state):
        self.ini["charter_json"]["kickoff"] = dict(state)

    def initiative_repos(self, tenant_id, iid):
        return [{"project_id": r, "repo_name": r} for r in self.repos]

    def tenant_repos(self, tenant_id):
        return [{"project_id": "p1", "name": "v1API", "workspace_id": "w"},
                {"project_id": "p2", "name": "Website", "workspace_id": "w"}]

    def set_repos(self, *, tenant_id, initiative_id, refs, added_by):
        names = {"1": "v1API", "2": "Website", "v1api": "v1API", "website": "Website"}
        out = []
        for r in refs:
            if r.lower() not in names:
                raise store.StoreError("not repos of this workspace: " + r)
            out.append({"project_id": names[r.lower()], "name": names[r.lower()]})
        self.repos += [o["name"] for o in out]
        return out

    def resolve_cell(self, tenant_id, level, scope_id, dtype):
        return {"R": [raci.SQUAD_USER_ID], "A": self.a_user, "C": ["u2"], "I": ["u3"],
                "a_source": "initiative:ini_1"}

    def get_user(self, uid, tenant_id):
        return self.users.get(uid)

    def propose_charter(self, *, tenant_id, initiative_id, charter, snapshot, actor_id,
                        jev=None):
        self.last_jev = jev
        for d in self.decisions.values():
            if d["status"] == "proposed":
                d["status"] = "superseded"
        self.next_id += 1
        self.decisions[self.next_id] = {"id": self.next_id, "status": "proposed",
                                        "decision_type": "charter_approval",
                                        "title": f"Project sheet v{charter['version']}",
                                        "body": charter, "raci_snapshot": dict(snapshot),
                                        "level": "initiative", "initiative_id": initiative_id}
        self.ini["charter_version"] = charter["version"]
        self.ini["charter_json"]["versions"].append(charter)
        return self.next_id

    def pending_charter(self, tenant_id, iid):
        for d in self.decisions.values():
            if d["status"] == "proposed":
                return d
        return None

    def get_decision(self, tenant_id, did):
        return self.decisions.get(did)

    def update_snapshot(self, tenant_id, did, patch):
        self.decisions[did]["raci_snapshot"].update(patch)

    def decide_charter(self, *, tenant_id, initiative_id, decision_id, user_id, approve,
                       note=""):
        d = self.decisions[decision_id]
        if not store.may_decide(d, user_id):
            raise store.StoreError("not_accountable")
        d["status"] = "active" if approve else "rejected"
        items = [x for x in d["body"]["decisions"] if x != "none"]
        self.ini["status"] = "inventory"
        return {"status": d["status"], "decision_id": decision_id, "items": items,
                "next_status": "inventory", "charter": d["body"]}


@pytest.fixture
def env(monkeypatch):
    fs = FakeStore()
    for name in ("get", "save_kickoff", "initiative_repos", "tenant_repos", "set_repos",
                 "resolve_cell", "get_user", "propose_charter", "pending_charter",
                 "get_decision", "update_snapshot", "decide_charter"):
        monkeypatch.setattr(store, name, getattr(fs, name))
    modes = {"mode": "shadow"}
    import flags.service as fsvc
    monkeypatch.setattr(fsvc, "get", lambda key, tenant_id=None, user_id=None, default=None,
                        **kw: modes["mode"] if key == "projects_mode" and tenant_id == T
                        else default)
    monkeypatch.setenv("SQ_PROJECTS_OPTIN_USERS", "u1")
    decide_calls = []
    verdict = {"act": True, "verdict": "yes", "outcome": "confident", "ask_human": False}

    def fake_decide(dtype, state, evidence, **kw):
        decide_calls.append({"type": dtype, "seam": kw.get("seam"), "evidence": evidence})
        v = dict(verdict)
        if dtype == "planning_ready":
            v["verdict"] = verdict.get("ready_verdict", "yes")
        return v

    from v2 import jev
    monkeypatch.setattr(jev, "decide", fake_decide)
    closed = []
    from v2.orchestration import session_manager
    monkeypatch.setattr(session_manager, "close", lambda sid, reason="": closed.append(reason))
    active = {"s": None}
    monkeypatch.setattr(session_manager, "get_active_session", lambda phone, tid=None: active["s"])
    monkeypatch.setattr(session_manager, "create_session",
                        lambda *a, **k: {"id": "s1", "state": ""})
    monkeypatch.setattr(session_manager, "update", lambda sid, **kw: None)
    sent_notify = []

    async def fake_deliver(approver, *, request=None, text="", reminder=False):
        sent_notify.append((approver.user_id, text))
        return type("D", (), {"channel": "slack"})()

    from v2 import approver_delivery
    monkeypatch.setattr(approver_delivery, "deliver", fake_deliver)
    scheduled = []
    monkeypatch.setattr(escalation, "schedule", lambda **kw: scheduled.append(kw) or {"id": "j"})
    out = []

    async def wa_send(phone, msg, channel, chat_id):
        out.append(msg)

    return {"fs": fs, "modes": modes, "decide": decide_calls, "verdict": verdict,
            "closed": closed, "notify": sent_notify, "scheduled": scheduled, "out": out,
            "wa_send": wa_send}


def _session():
    return {"id": "s1", "phone": "+100", "tenant_id": T,
            "data": {"initiative_id": "ini_1", "initiative_user_id": "u1"}}


def _say(env, text):
    asyncio.run(kickoff.kickoff_reply(_session(), text, channel="whatsapp", chat_id="c",
                                      wa_send=env["wa_send"]))
    return env["out"][-1] if env["out"] else ""


def _start(env):
    ini = env["fs"].get(T, "ini_1")
    asyncio.run(kickoff.start(tenant_id=T, user=env["fs"].users["u1"], initiative=ini,
                              phone="+100", workspace_id="w", channel="whatsapp",
                              chat_id="c", wa_send=env["wa_send"], lang="en"))


def _run_to_charter(env):
    _start(env)
    assert "Which repos" in env["out"][-1]
    _say(env, "1, website")
    assert env["fs"].repos == ["v1API", "Website"]
    answers = ["Customers can pay with Tamara at checkout", "our customers",
               "Stripe card payments", "Tamara checkout, refunds", "nothing",
               "deadline next month"]
    for a in answers:
        _say(env, a)


def test_on_mode_jev_contradiction_adds_a_challenge(env):
    env["modes"]["mode"] = "on"
    _run_to_charter(env)
    st = env["fs"].ini["charter_json"]["kickoff"]
    assert any(c.get("source") == "jev" for c in st["contradictions"])


def test_on_mode_jev_not_ready_asks_one_more_question_only(env):
    env["modes"]["mode"] = "on"
    env["verdict"]["verdict"] = "no"
    env["verdict"]["ready_verdict"] = "no"
    _run_to_charter(env)
    st = env["fs"].ini["charter_json"]["kickoff"]
    assert st["stage"] == "discuss" and st.get("_jev_extra_q")
    _say(env, "nothing else")
    assert env["fs"].ini["charter_json"]["kickoff"]["stage"] == "review"


def test_change_in_review_creates_next_version(env):
    _run_to_charter(env)
    _say(env, "Also support Tabby")
    fs = env["fs"]
    pend = fs.pending_charter(T, "ini_1")
    assert pend["body"]["version"] == 2
    assert any("Tabby" in x for x in pend["body"]["decisions"])
    assert sum(1 for d in fs.decisions.values() if d["status"] == "superseded") == 1


def test_non_accountable_cannot_approve_and_a_is_asked(env, monkeypatch):
    env["fs"].a_user = "u2"
    monkeypatch.setenv("SQ_PROJECTS_OPTIN_USERS", "u1,u2")
    _run_to_charter(env)
    assert "sent it to Sara" in env["out"][-1]
    assert [u for u, _t in env["notify"]] == ["u2"]   # A asked (opted), C=u2 skipped as A
    _say(env, "approve")
    assert "Only the accountable person" in env["out"][-1]
    assert env["fs"].pending_charter(T, "ini_1")["status"] == "proposed"


def test_cancel_pauses_and_keeps_answers(env):
    _start(env)
    _say(env, "skip")
    _say(env, "pay with Tamara")
    _say(env, "cancel")
    # the session ENDS (a terminal state) — "paused" is a non-terminal spec state
    # and kept the chat session active forever, blocking /project resume
    assert "resume" in env["out"][-1] and env["closed"][-1] == "cancelled"
    assert env["fs"].ini["charter_json"]["kickoff"]["slots"]["goal"] == "pay with Tamara"


def test_leftover_paused_projects_session_is_replaced_but_a_paused_spec_is_not(monkeypatch):
    from initiatives import kickoff
    from v2.orchestration import session_manager
    closed, active = [], {}
    monkeypatch.setattr(session_manager, "close", lambda sid, reason="": closed.append((sid, reason)))
    monkeypatch.setattr(session_manager, "get_active_session", lambda phone, tid=None: active["s"])
    monkeypatch.setattr(session_manager, "create_session", lambda *a, **k: {"id": "new"})
    monkeypatch.setattr(session_manager, "update", lambda sid, **kw: None)
    kw = dict(phone="p", tenant_id=T, workspace_id="w", channel="slack", chat_id="c",
              initiative_id="ini_1", user_id="u1")
    active["s"] = {"id": "old", "state": "paused", "data": {"initiative_id": "ini_0"}}
    assert kickoff.open_session(**kw) == "new" and closed == [("old", "cancelled")]
    active["s"] = {"id": "spec", "state": "paused", "data": {"spec_id": "x"}}
    assert kickoff.open_session(**kw) is None and len(closed) == 1


def test_close_reasons_always_map_to_a_terminal_session_state(env):
    from initiatives import kickoff
    for reason in ("paused", "superseded", "projects_off", "project_missing", "review_paused",
                   "completed", "cancelled"):
        kickoff._close("sid", reason)
    assert set(env["closed"]) <= set(kickoff._TERMINAL_STATES)
    assert env["closed"][-2:] == ["completed", "cancelled"]


def test_bad_repo_refs_show_the_menu_again(env):
    _start(env)
    _say(env, "repo-of-someone-else")
    assert "couldn't match" in env["out"][-1] and "v1API" in env["out"][-1]
    assert env["fs"].ini["charter_json"]["kickoff"]["stage"] == "repos"


def test_arabic_reply_switches_language(env):
    _start(env)
    out = _say(env, "تخطي")
    assert "تمام" in out


def test_request_charter_approval_skips_c_who_is_requester(env):
    fs = env["fs"]
    did = fs.propose_charter(tenant_id=T, initiative_id="ini_1",
                             charter={"version": 1, "decisions": []},
                             snapshot={"A": "u1", "C": ["u1", "u2"], "I": []}, actor_id="u1")
    patch = asyncio.run(approvals.request_charter_approval(
        tenant_id=T, initiative=fs.ini, decision_id=did, requester_id="u1"))
    assert [c["user_id"] for c in patch["consulted"]] == ["u2"]


def test_parse_llm_tolerates_fences():
    assert kickoff._parse_llm('~~~json\n{"risks": ["r"]}\n~~~') == {"risks": ["r"]}
    assert kickoff._parse_llm("no json") == {}
    assert kickoff._parse_llm("{broken") == {}


def test_state_helpers_used_by_flow():
    st = ks.new_state(kind="new", lang="en")
    assert st["stage"] == "repos" and kickoff.PROJECT_KICKOFF == "project_kickoff"


def test_charter_decision_carries_the_jev_verdict(env):
    _run_to_charter(env)
    j = env["fs"].last_jev
    assert j["verdict"] == "yes" and any("planning_ready" in e for e in j["evidence"])


def test_open_question_routed_to_a_logged_and_escalated(env, monkeypatch):
    rows = {}
    monkeypatch.setattr(store, "open_question", lambda **kw: rows.setdefault("q", kw) and 55)
    monkeypatch.setattr(store, "update_snapshot", lambda t, did, patch: rows.setdefault(
        "snap", {}).update(patch))
    from initiatives import question_queue
    monkeypatch.setattr(question_queue, "open_rows", lambda t, i: [])
    monkeypatch.setattr(question_queue, "shown_gates", lambda t, i, exclude=0: [])
    monkeypatch.setattr(question_queue, "position", lambda t, i, row: (1, 1))
    did = asyncio.run(approvals.ask_open_question(tenant_id=T, initiative=env["fs"].ini,
                                                  question="Keep Stripe for refunds?"))
    assert did == 55 and rows["q"]["snapshot"]["A"] == "u1"
    assert rows["q"]["decision_type"] == "open_question"
    assert rows["snap"]["asked"]["user_id"] == "u1"
    assert rows["snap"]["consulted"][0]["user_id"] == "u2"
    assert env["scheduled"][-1]["decision_id"] == 55
