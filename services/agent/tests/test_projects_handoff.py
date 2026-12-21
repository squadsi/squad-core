"""test_projects_handoff — R8.8: /project assign <role> <person> (role first or
last, A = takeover), the 'handoff' decision row, the brief sent to the new
person only where projects-timeline is on, and the brief's content (goal,
scope, decisions, blockers, code map hidden for plain audiences)."""
from __future__ import annotations

import asyncio
import contextlib

import pytest

from initiatives import handoff, store
from tests.test_projects_timeline import INI, T, _ctx, _Cur, _fixture_compute, cmd_env, flags  # noqa: F401 — fixtures

# ── handoff (R8.8) ───────────────────────────────────────────────────────

def test_parse_assign_role_first_or_last_and_takeover():
    assert handoff.parse_assign("lead sara@x.com") == {"template": "lead", "replace_a": False,
                                                       "who": "sara@x.com"}
    assert handoff.parse_assign("sara@x.com contributor")["template"] == "contributor"
    assert handoff.parse_assign("A sara@x.com") == {"template": "owner", "replace_a": True,
                                                    "who": "sara@x.com"}
    assert handoff.parse_assign("sara@x.com") is None


def test_brief_has_goal_scope_decisions_blockers_and_hides_code_for_plain():
    d = {"initiative_id": "ini_1", "name": "Payments", "status": "executing",
         "goal": "Customers pay with Tamara", "scope_in": ["checkout"], "scope_out": ["refunds"],
         "decisions": [{"id": 3, "title": "Use Tamara"}], "decisions_total": 1,
         "progress": {"milestones_total": 2, "milestones_done": 1,
                      "current": {"n": 2, "outcome": "refunds", "specs_done": 1,
                                  "specs_total": 3}},
         "blockers": _fixture_compute()["blockers"], "open_questions": [],
         "repos": ["api"], "code": {"total": 4, "by_repo": {"api": 4}}, "roles": ["owner"],
         "next_actions": [{"text": "Merge spec 2", "who": "Lead"}]}
    en = handoff.render_brief(d, "en", technical=True)
    for part in ("Handoff brief", "Customers pay with Tamara", "In scope", "Out of scope",
                 "#3 Use Tamara", "Blockers", "Code map", "Next 3 actions", "goal 2"):
        assert part in en, part
    plain = handoff.render_brief(d, "ar", technical=False)
    assert "ملخّص الاستلام" in plain and "Code map" not in plain and "خريطة الكود" not in plain
    assert "github" not in plain


def test_assign_command_accepts_role_first(cmd_env, monkeypatch):  # noqa: F811
    from commands.handlers import project as P
    from initiatives import raci
    monkeypatch.setattr(store, "resolve_cell", lambda *a: {"A": "u1"})
    monkeypatch.setattr(store, "find_user", lambda t, ref: {"id": "u2", "name": "Sara",
                                                            "tenant_id": T})
    got = {}

    async def assign(**kw):
        got.update(kw)
        return {"plan": raci.Plan(), "brief": {"sent": True}}
    monkeypatch.setattr(handoff, "assign", assign)
    res = asyncio.run(P.cmd_project(_ctx(), "assign ini_1 A sara@x.com"))
    assert got["template"] == "owner" and got["replace_a"] is True
    assert "handoff brief" in res.text
    asyncio.run(P.cmd_project(_ctx(), "assign ini_1 sara@x.com viewer"))
    assert got["template"] == "viewer" and got["replace_a"] is False


def test_api_raci_assign_goes_through_the_handoff(cmd_env, monkeypatch):  # noqa: F811
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api import initiatives as api
    from api.auth import require_auth
    from initiatives import raci
    app = FastAPI()
    app.include_router(api.router)
    app.dependency_overrides[require_auth] = lambda: {"id": "s", "user_id": "u1", "tenant_id": T}
    monkeypatch.setattr(store, "resolve_cell", lambda *a: {"A": "u1"})
    monkeypatch.setattr(store, "find_user", lambda t, ref: {"id": "u2", "tenant_id": T})
    got = {}

    async def assign(**kw):
        got.update(kw)
        return {"plan": raci.Plan(notes=["x"]), "decision_id": 9, "brief": {"sent": True}}
    monkeypatch.setattr(handoff, "assign", assign)
    r = TestClient(app).post("/api/initiatives/ini_1/raci", json={"user": "sara@x.com",
                                                                   "template": "lead"})
    assert r.status_code == 200 and r.json()["decision_id"] == 9 and r.json()["brief_sent"]
    assert got["template"] == "lead" and got["source"] == "api" and got["target"]["id"] == "u2"
