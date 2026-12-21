"""Phase 7 (2026-10-29) — infrastructure / cost (Acme Funnels forensics §5.9/§5.10).

22  Squad's own LLM work for a project is on the project's cost: Jev calls made
    inside a project's flow carry the initiative even when the caller didn't pass
    it; the end-of-goal real runs (goal_run), design checks and Squad-team PR
    checks have their own project-cost lines.
23  "No projects configured for your workspace" → the real reason (not a member /
    no projects / unknown), the admins named (AR/EN) + one admin card
    «فلان طلب وما عنده مشاريع — ضيفه؟» with one-click add.
24  The paused-project leak (Phase 1 F) still holds — its tests stay green
    (tests/test_phase1_honesty_*), the prod read-only check is in PHASE6-7-REPORT.md.
"""
from __future__ import annotations

import asyncio
import pathlib
import types

import pytest

_AGENT = pathlib.Path(__file__).resolve().parents[1]


def _run(coro):
    return asyncio.run(coro)


# ── 22 ────────────────────────────────────────────────────────────────────

def test_jev_call_inside_a_project_flow_is_the_projects(monkeypatch):
    from cost import context as cctx
    from v2 import jev
    from v2 import jev_decisions as jd
    rows = []
    monkeypatch.setattr(jd, "enqueue", lambda row: rows.append(row) or True)
    with cctx.project_scope(tenant_id="tenant_aa43", initiative_id="ini_f", project_stage="kickoff"):
        jev.decide("charter_challenge", {"s": 1}, ["evidence"], question="ok?", mode="off")
    jev.decide("charter_challenge", {"s": 1}, ["evidence"], question="ok?", mode="off")
    assert rows[0]["initiative_id"] == "ini_f" and rows[0]["tenant_id"] == "tenant_aa43"
    assert rows[1]["initiative_id"] is None            # outside a project: unchanged
    jev.decide("x", {}, ["e"], question="q", mode="off", initiative_id="ini_other",
               tenant_id="t2")
    assert rows[2]["initiative_id"] == "ini_other"     # an explicit id always wins


def test_goal_run_is_attributed_to_the_project(monkeypatch, tmp_path):
    from cost import context as cctx
    from initiatives import goal_run, store
    seen = {}

    async def _inner(tid, ini, m, **kw):
        c = cctx.get()
        seen.update(initiative=c.initiative_id, stage=c.project_stage, ms=c.milestone_id)
        return {"verdict": goal_run.PASSED}
    monkeypatch.setattr(goal_run, "_run_for_milestone", _inner)
    _run(goal_run.run_for_milestone("t", {"id": "ini_f"}, {"id": 48, "epic_id": 9}))
    assert seen == {"initiative": "ini_f", "stage": "goal_run", "ms": 48}
    assert cctx.get().initiative_id is None


def test_new_cost_lines_have_labels():
    from initiatives import costs
    for k in ("goal_run", "design_check", "ops_pr", "kickoff", "plan", "inventory", "jev"):
        assert k in costs.STAGE_LABELS
    src = (_AGENT / "job_queue" / "durable_handlers.py").read_text()
    assert '_project_cost(job, ctx, "design_check")' in src
    assert '_project_cost(job, ctx, "ops_pr")' in src


# ── 23 ────────────────────────────────────────────────────────────────────

@pytest.fixture
def ws(monkeypatch):
    import db
    from identity import no_projects as np
    from identity import resolver
    state = {"users": {"user_sara": {"id": "user_sara", "name": "Sara", "tenant_id": "t1",
                                     "phone": "+9621"},
                       "user_alex": {"id": "user_alex", "name": "Alex", "tenant_id": "t1",
                                     "role": "owner", "lang": "ar"},
                       "user_aya": {"id": "user_aya", "name": "Aya", "tenant_id": "t1",
                                    "role": "super_admin"}},
             "projects": {"p1": {"name": "Acme V1", "tenant_id": "t1"},
                          "p2": {"name": "Main App", "tenant_id": "t1"},
                          "px": {"name": "Other tenant", "tenant_id": "t2"}},
             "members": [], "phone": {"+9621": "user_sara"}}
    monkeypatch.setattr(resolver, "get_user",
                        lambda phone: state["users"].get(state["phone"].get(phone, "")))
    monkeypatch.setattr(db, "get_user", lambda uid: state["users"].get(uid))
    monkeypatch.setattr(resolver, "load_json", lambda name: state["projects"])
    monkeypatch.setattr(db, "get_tenant_users_by_roles",
                        lambda t, roles: [u for u in state["users"].values()
                                          if u.get("role") in roles and u["tenant_id"] == t])
    monkeypatch.setattr(db, "get_user_projects",
                        lambda uid: [{"id": p} for u, p in state["members"] if u == uid])
    monkeypatch.setattr(db, "add_membership",
                        lambda uid, pid, tid, role="feature_enabler": state["members"].append((uid, pid)))
    return state, np


def test_not_a_member_says_so_and_names_the_admins(ws, monkeypatch):
    state, np = ws
    monkeypatch.setattr(np, "_ask_admins_bg", lambda *a, **k: state.setdefault("asked", True))
    en = np.reply("+9621", "t1", "en", request_text="add a report")
    assert "not a member of any project" in en and "Alex or Aya" in en
    assert state.get("asked")
    ar = np.reply("+9621", "t1", "ar")
    assert "لسّا ما إنت عضو بأي مشروع" in ar and "Alex أو Aya" in ar
    assert "No projects configured" not in en


def test_empty_workspace_and_unknown_user(ws, monkeypatch):
    state, np = ws
    monkeypatch.setattr(np, "_ask_admins_bg", lambda *a, **k: None)
    state["projects"] = {"px": {"name": "Other", "tenant_id": "t2"}}
    assert "has no projects set up yet" in np.reply("+9621", "t1", "en")
    assert "ما فيها مشاريع" in np.reply("+9621", "t1", "ar")
    assert "couldn't match you" in np.reply("+000", "t1", "en")


def test_reply_never_raises(monkeypatch):
    from identity import no_projects as np
    monkeypatch.setattr(np, "diagnose", lambda *a: 1 / 0)
    assert "No projects configured" in np.reply("+1", "t", "en")


class _Audit:
    def __init__(self):
        self.rows = []

    def record(self, action, **kw):
        self.rows.append({"action": action, **kw, "details": dict(kw.get("details") or {},
                                                                  tenant_id=kw.get("tenant_id"))})
        return len(self.rows)

    def find(self, action, *, target="", since_hours=72, limit=50):
        return [r for r in reversed(self.rows) if r["action"] == action
                and (not target or r.get("target") == target)][:limit]


def test_admins_get_one_card_with_one_click_buttons(ws, monkeypatch):
    state, np = ws
    from chat import direct
    from security import audit
    a = _Audit()
    monkeypatch.setattr(audit, "record", a.record)
    monkeypatch.setattr(audit, "find", a.find)
    cards = []

    async def _card(tid, user, **kw):
        cards.append((user["id"], kw))
        return {"sent": True}
    monkeypatch.setattr(direct, "send_card", _card)
    info = np.diagnose("+9621", "t1")
    assert info["kind"] == "not_member" and [p["id"] for p in info["projects"]] == ["p1", "p2"]
    assert _run(np.ask_admins("t1", info, "add a report")) == 2
    assert _run(np.ask_admins("t1", info, "again")) == 0          # once per person per 24 h
    uid, kw = next(c for c in cards if c[0] == "user_alex")
    assert kw["kind"] == np.KIND and "Sara طلب وما عنده مشاريع — ضيفه؟" in kw["body"]
    labels = [b.label for b in kw["buttons"]]
    assert labels[:2] == ["➕ Acme V1", "➕ Main App"] and "➕ كل المشاريع" in labels
    assert kw["data"] == {"user_id": "user_sara", "projects": ["p1", "p2"], "all": ["p1", "p2"]}


def test_admin_press_adds_and_tells_the_person(ws, monkeypatch):
    state, np = ws
    from chat import direct, repo
    from identity import resolver
    from security import audit
    a = _Audit()
    monkeypatch.setattr(audit, "record", a.record)
    monkeypatch.setattr(audit, "find", a.find)
    claimed = set()
    monkeypatch.setattr(repo, "claim", lambda aid, **kw: (aid not in claimed and not claimed.add(aid))
                        and {"id": aid})
    monkeypatch.setattr(repo, "release", lambda aid, **kw: claimed.discard(aid))
    monkeypatch.setattr(resolver, "invalidate_cache", lambda prefix="": None)
    told = []

    async def _send(t, u, en, ar, **kw):
        told.append((u["id"], en))
        return {"sent": True}
    monkeypatch.setattr(direct, "send_text", _send)
    card = {"id": "A1", "tenant_id": "t1", "actor_user_id": "user_alex", "kind": np.KIND,
            "subject_json": {"lang": "ar", "ui": {"user_id": "user_sara", "projects": ["p1", "p2"],
                                                  "all": ["p1", "p2"]}}}
    r = _run(np.click(tenant_id="t1", user_id="user_aya", a=card, key="p0", channel="slack"))
    assert not r.ok and "لحدا تاني" in r.reply                        # someone else's card
    r = _run(np.click(tenant_id="t1", user_id="user_alex", a=card, key="all", channel="slack"))
    assert r.ok and state["members"] == [("user_sara", "p1"), ("user_sara", "p2")]
    assert told and told[0][0] == "user_sara" and "Acme V1, Main App" in told[0][1]
    assert a.find(np.ADDED)[0]["details"]["added"] == ["p1", "p2"]
    r = _run(np.click(tenant_id="t1", user_id="user_alex", a=card, key="p0", channel="slack"))
    assert r.state == "already"


def test_admin_role_rechecked_at_the_press(ws, monkeypatch):
    state, np = ws
    from chat import repo
    monkeypatch.setattr(repo, "claim", lambda aid, **kw: {"id": aid})
    state["users"]["user_alex"]["role"] = "feature_enabler"
    card = {"id": "A1", "tenant_id": "t1", "actor_user_id": "user_alex", "kind": np.KIND,
            "subject_json": {"lang": "en", "ui": {"user_id": "user_sara", "projects": ["p1"]}}}
    r = _run(np.click(tenant_id="t1", user_id="user_alex", a=card, key="p0", channel="slack"))
    assert not r.ok and "Only a workspace admin" in r.reply and state["members"] == []


def test_card_press_is_routed(monkeypatch):
    from chat import actions, repo
    from identity import no_projects as np
    monkeypatch.setattr(repo, "get_action", lambda aid: {"id": aid, "kind": "member_add"})
    got = []

    async def _click(**kw):
        got.append(kw)
        return actions.ClickResult(True, "ok", "done")
    monkeypatch.setattr(np, "click", _click)
    res = _run(actions._click(tenant_id="t1", user_id="user_alex", action_id="A1", key="p0",
                              channel="slack"))
    assert res.ok and got[0]["key"] == "p0"


def test_spec_pipeline_uses_the_real_reason():
    src = (_AGENT / "v2" / "orchestration" / "spec_orchestrator.py").read_text()
    assert "No projects configured for your workspace" not in src
    assert src.count("_no_projects(phone, tenant_id") == 5


# ── 24 ────────────────────────────────────────────────────────────────────

def test_phase1_pause_guard_tests_still_present():
    names = sorted(p.name for p in (_AGENT / "tests").glob("test_phase1_honesty*"))
    assert names, "phase 1 F tests must stay in the suite"
    txt = "".join((_AGENT / "tests" / n).read_text() for n in names)
    assert "halt_watch" in txt and "paused" in txt
