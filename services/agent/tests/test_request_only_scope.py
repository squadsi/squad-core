"""Request-only (tech_support) scope — judges' finding 25 Dec 2026.

  * GET /api/specs + /api/specs/<id>: own requests only, no code fields (security/code_visibility.py)
  * plan approval follows the role matrix: tech_support's ✅ hands the plan to an approver
    (identity/permissions.py approve_plan, v2/plan_handoff.py); owner / admin unchanged
  * chat: no pull-request / commit link for a reader without view_code (shared.wa_send hook)
"""
from __future__ import annotations

import asyncio

import pytest

from identity.permissions import ROLE_PERMISSIONS, normalize_role, role_has
from security import code_visibility as cv

# ── role matrix ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("role", ["owner", "super_admin", "senior_reviewer", "reviewer", "feature_enabler"])
def test_every_role_but_request_only_can_approve_a_plan(role):
    assert "approve_plan" in ROLE_PERMISSIONS[role]
    assert role_has(role, "approve_plan")


def test_request_task_never_implies_approval_or_code():
    assert ROLE_PERMISSIONS["tech_support"] == ["request_task"]
    assert not role_has("tech_support", "approve_plan")
    assert not role_has("tech_support", "view_code")


@pytest.mark.parametrize("raw,norm", [("Admin", "super_admin"), ("developer", "feature_enabler"),
                                      ("support", "tech_support"), ("tech-support", "tech_support"),
                                      ("viewer", "tech_support"), ("", ""), (None, ""), ("ghost", "")])
def test_normalize_role_legacy_names(raw, norm):
    assert normalize_role(raw) == norm


def test_unknown_role_has_nothing():
    assert not role_has("", "view_code") and not role_has("ghost", "approve_plan")


# ── chat links ───────────────────────────────────────────────────────────

DONE = ("✅ Done — build verified; the pull request is ready for review:\n"
        "• local://sample/bookshelf/pull/1\n"
        "✅ Repo tests (python -m pytest): 7 passed")


def test_strip_code_links_removes_pr_line_keeps_the_rest():
    out = cv.strip_code_links(DONE)
    assert "local://" not in out and "/pull/" not in out
    assert out.startswith("✅ Done") and "7 passed" in out
    assert "\n•\n" not in out and not any(ln.strip() == "•" for ln in out.split("\n"))


@pytest.mark.parametrize("url", [
    "https://github.com/acme/api/pull/12", "https://github.com/acme/api/commit/0a1b2c3d",
    "https://gitlab.com/acme/api/-/merge_requests/3", "https://bitbucket.org/acme/api/pull-requests/2",
    "https://github.com/acme/api/tree/squad/fix-1", "https://github.com/acme/api/blob/main/app.py",
    "https://github.com/acme/api/compare/main...squad/x"])
def test_strip_code_links_every_code_host_link(url):
    assert url not in cv.strip_code_links(f"See {url} for details.")


def test_strip_code_links_keeps_other_links_and_is_idempotent():
    t = "Open https://example.com/help for help."
    assert cv.strip_code_links(t) == t
    once = cv.strip_code_links(DONE)
    assert cv.strip_code_links(once) == once


def _users(monkeypatch, rows):
    import db
    cv._reset_for_tests()
    monkeypatch.setattr(db, "get_user_by_phone", lambda key, tenant_id="": rows.get(key), raising=False)
    monkeypatch.setattr(db, "get_user", lambda key: rows.get(key), raising=False)


def test_chat_redaction_by_recipient_role(monkeypatch):
    _users(monkeypatch, {"web:usr_ts": {"id": "usr_ts", "role": "tech_support"},
                         "web:usr_own": {"id": "usr_own", "role": "owner"}})
    assert "local://" not in cv.redact_for_recipient("web:usr_ts", DONE)
    assert cv.redact_for_recipient("web:usr_own", DONE) == DONE
    # nobody resolves (approver DM to an e-mail / chat handle): unchanged
    assert cv.redact_for_recipient("someone@x.example", DONE) == DONE


def test_wa_send_raw_applies_the_redaction(monkeypatch):
    import shared
    _users(monkeypatch, {"web:usr_ts": {"id": "usr_ts", "role": "tech_support"}})
    import channels
    sent = []

    async def fake_send_text(to, text, **k):
        sent.append(text)
        return "id1"
    monkeypatch.setattr(channels, "send_text", fake_send_text)
    asyncio.run(shared._wa_send_raw("web:usr_ts", DONE, "web", "web:usr_ts"))
    assert sent and all("local://" not in t for t in sent) and "7 passed" in sent[-1]


# ── API ──────────────────────────────────────────────────────────────────

SPEC_OWN = {"id": "spec_own", "ref_code": "S-OWN111", "tenant_id": "t1", "session_id": "s1",
            "phone": "web:usr_ts", "state": "completed", "user_message": "Add a count endpoint",
            "analysis": {"dag": ["x"], "manual_steps": [{"docs": ["README.md"]}]},
            "acceptance_criteria": ["app/books.py returns 7"]}
SPEC_OTHER = dict(SPEC_OWN, id="spec_other", ref_code="S-OTH222", phone="web:usr_owner")
TODO = {"id": "todo_1", "order_idx": 0, "description": "Add GET /books/count in `app/books.py`",
        "state": "complete", "project_ids": ["proj_1"]}
MS = {"id": "ms_1", "ref_code": "S-OWN111.M1", "spec_seq": 1, "todo_id": "todo_1", "project_id": "proj_1",
      "title": "Count endpoint", "status": "complete", "pr_url": "https://github.com/acme/api/pull/9",
      "pr_branch": "squad/count", "data": {"last_error": "diff --git a/app/books.py"}}
EVENT = {"id": 1, "event_type": "pr_opened", "actor": "squad", "actor_id": "x",
         "payload": {"diff": "+def count():", "commit": "0a1b2c3d4e5f"}, "ts": "2026-12-25"}


@pytest.fixture()
def api(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import api.specs as specs
    from api.auth import require_auth
    calls = []
    roles = {"usr_ts": "tech_support", "usr_owner": None}

    def fetch_all(sql, params=()):
        calls.append((" ".join(sql.split()), params))
        if "FROM specs" in sql:
            rows = [SPEC_OWN, SPEC_OTHER]
            if "LOWER(phone) = ANY" in sql:
                rows = [r for r in rows if r["phone"].lower() in params[1]]
            return [dict(r, created_at="2026-12-25", updated_at="2026-12-25") for r in rows]
        if "FROM session_events" in sql:
            return [EVENT]
        if "FROM projects" in sql:
            return [{"id": "proj_1", "name": "bookshelf"}]
        return []

    def fetch_one(sql, params=()):
        if "FROM specs WHERE id" in sql:
            return {"id": params[0]} if params[0] in ("spec_own", "spec_other") else None
        return {"todos": 1, "milestones": 1, "failed": 0}

    monkeypatch.setattr(specs.db, "fetch_all", fetch_all)
    monkeypatch.setattr(specs.db, "fetch_one", fetch_one)
    monkeypatch.setattr(specs._v2_spec, "get_spec",
                        lambda sid: dict({"spec_own": SPEC_OWN, "spec_other": SPEC_OTHER}[sid]))
    monkeypatch.setattr(specs._v2_spec, "list_todos_for_spec", lambda sid: [dict(TODO)])
    monkeypatch.setattr(specs._v2_spec, "list_milestones_for_spec", lambda sid: [dict(MS)])
    import security.admin_roles as ar
    monkeypatch.setattr(ar, "session_admin_role",
                        lambda s: "owner" if s.get("user_id") == "usr_owner" else None)
    import db
    monkeypatch.setattr(db, "get_user", lambda uid: {"id": uid, "tenant_id": "t1", "role": roles.get(uid)}
                        if uid in roles else None, raising=False)
    import v2.orchestration.reviewer_route as rr
    monkeypatch.setattr(rr, "linked_identities", lambda keys, tenant_id: {k.lower() for k in keys})

    def client(user_id):
        app = FastAPI()
        app.include_router(specs.router)
        app.dependency_overrides[require_auth] = lambda: {"tenant_id": "t1", "user_id": user_id,
                                                          "email": f"{user_id}@x.example"}
        return TestClient(app)
    client.calls = calls
    return client


def test_list_request_only_sees_only_own_requests(api):
    rows = api("usr_ts").get("/api/specs").json()
    assert [r["id"] for r in rows] == ["spec_own"]
    sql, params = next(c for c in api.calls if "FROM specs" in c[0])
    assert "LOWER(phone) = ANY" in sql and "web:usr_ts" in params[1]


def test_list_owner_sees_the_company(api):
    rows = api("usr_owner").get("/api/specs").json()
    assert {r["id"] for r in rows} == {"spec_own", "spec_other"}


def test_detail_other_users_request_is_404_for_request_only(api):
    assert api("usr_ts").get("/api/specs/spec_other").status_code == 404


def test_detail_own_request_has_no_code_fields(api):
    r = api("usr_ts").get("/api/specs/spec_own")
    assert r.status_code == 200
    body = r.text
    for leak in ("pull/9", "squad/count", "diff --git", "+def count", "0a1b2c3d", "README.md", "app/books.py",
                 "pr_url", "pr_branch", "payload", "analysis", "acceptance_criteria", "project_ids"):
        assert leak not in body, leak
    d = r.json()
    assert d["spec"]["code_hidden"] is True and d["spec"]["ref_code"] == "S-OWN111"
    assert d["todos"][0]["milestones"][0]["status"] == "complete"


def test_detail_owner_keeps_full_view(api):
    d = api("usr_owner").get("/api/specs/spec_other").json()
    assert d["todos"][0]["milestones"][0]["pr_url"].endswith("/pull/9")
    assert d["events"][0]["payload"]["diff"]


def test_session_without_user_row_fails_closed(monkeypatch):
    import db
    import security.admin_roles as ar
    monkeypatch.setattr(ar, "session_admin_role", lambda s: None)
    monkeypatch.setattr(db, "get_user", lambda uid: None, raising=False)
    assert cv.session_role({"tenant_id": "t1", "user_id": "usr_x"}) == ""
    assert not cv.session_can_view_code({"tenant_id": "t1", "user_id": "usr_x"})
    assert not cv.session_can_view_code({"tenant_id": "t1"})


def test_platform_super_admin_views_code(monkeypatch):
    import security.admin_roles as ar
    monkeypatch.setattr(ar, "session_admin_role", lambda s: "platform_super_admin")
    assert cv.session_can_view_code({"tenant_id": "t1", "email": "root@x.example"})


# ── plan approval ────────────────────────────────────────────────────────


def test_requester_text_names_at_most_three_approvers():
    from v2 import plan_handoff as ph
    out = ph.requester_text("en", ["A", "B", "C", "D", "E"], "S-ABC123")
    assert "A, B, C (+2)" in out and "D" not in out
    assert "sent to A, B for approval" in ph.requester_text("en", ["A", "A", "B"], "S-1")
    assert "S-ABC123" in ph.requester_text("ar", ["A"], "S-ABC123")


def test_may_approve_follows_the_matrix(monkeypatch):
    from v2 import plan_handoff as ph
    _users(monkeypatch, {"web:usr_ts": {"role": "tech_support"}, "web:usr_own": {"role": "owner"},
                         "web:usr_adm": {"role": "admin"}, "web:usr_none": {"role": None}})
    assert not ph.may_approve("web:usr_ts", "t1")
    assert ph.may_approve("web:usr_own", "t1")
    assert ph.may_approve("web:usr_adm", "t1")
    assert ph.may_approve("web:usr_none", "t1")      # no role: unchanged behaviour
    assert ph.may_approve("web:nobody", "t1")        # unknown user: unchanged behaviour
    approved = {"data": {"plan_handoff": {"status": "approved"}}}
    assert ph.may_approve("web:usr_ts", "t1", approved)


def _orch_for_gate(monkeypatch, role):
    from v2.orchestration import feedback_window as fw
    from v2.orchestration import session_manager
    from v2.orchestration import spec_orchestrator as so
    _users(monkeypatch, {"web:usr_x": {"role": role}})
    import v2.spec as vspec
    monkeypatch.setattr(vspec, "get_spec", lambda sid: {"id": sid, "ref_code": "S-ABC123"})
    monkeypatch.setattr(vspec, "list_todos_for_spec", lambda sid: [{"id": "t1", "state": "pending"}])
    monkeypatch.setattr(vspec, "update_spec", lambda *a, **k: None)
    pi = fw.PendingIntent(action="approve", scope="all", points=[], feedback_buffer="", opened_at=0, fire_at=0)
    monkeypatch.setattr(fw, "mark_firing", lambda sid: pi)
    monkeypatch.setattr(fw, "close_window", lambda sid: None)
    updates = []
    monkeypatch.setattr(session_manager, "update", lambda sid, **k: updates.append(k))
    handed = []

    async def fake_hand_off(session, *, tenant_id, phone):
        handed.append(phone)
        return "HANDED OFF"
    monkeypatch.setattr(so._plan_handoff, "hand_off", fake_hand_off)
    orch = so.SpecOrchestrator.__new__(so.SpecOrchestrator)
    started = []

    async def fake_start(*a, **k):
        started.append(1)
        return "STARTED"
    orch._start_execution = fake_start
    session = {"id": "sess1", "phone": "web:usr_x", "data": {"spec_id": "spec_1"}}
    return orch, session, handed, started, updates


def test_request_only_approve_hands_off_and_starts_nothing(monkeypatch):
    orch, session, handed, started, updates = _orch_for_gate(monkeypatch, "tech_support")
    out = asyncio.run(orch._fire_pending_intent(session, "t1", "ws", "web", "web:usr_x"))
    assert out == "HANDED OFF" and handed == ["web:usr_x"] and not started
    assert {"state": "spec_pending_approval"} in updates


def test_request_only_pipeline_gate_hands_off(monkeypatch):
    orch, session, handed, started, updates = _orch_for_gate(monkeypatch, "tech_support")
    out = asyncio.run(orch._fire_pipeline_intent(session, stage="plans", tenant_id="t1", workspace_id="ws",
                                                 channel="web", chat_id="web:usr_x"))
    assert out == "HANDED OFF" and {"state": "spec_plans_pending_approval"} in updates


def test_post_approve_ack_is_not_sent_for_request_only(monkeypatch):
    from v2.orchestration import session_ux
    _users(monkeypatch, {"web:usr_x": {"role": "tech_support"}})
    assert session_ux.post_approve_ack(object(), {"id": "s1", "phone": "web:usr_x", "tenant_id": "t1",
                                                  "state": "spec_pending_approval"}, "web", "c") is False


def test_hand_off_notifies_approvers_once_and_persists(monkeypatch):
    from identity.approvers import Approver
    from v2 import approver_delivery
    from v2 import plan_handoff as ph
    from v2.orchestration import session_manager
    store = {"id": "s1", "phone": "web:usr_x", "tenant_id": "t1", "data": {"spec_id": "spec_1"}}
    monkeypatch.setattr(session_manager, "get_session_by_id", lambda sid: dict(store))
    monkeypatch.setattr(session_manager, "update", lambda sid, **k: store.update(k))
    monkeypatch.setattr(session_manager, "reply_lang", lambda *a, **k: "en")
    import v2.spec as vspec
    monkeypatch.setattr(vspec, "get_spec", lambda sid: {"id": sid, "ref_code": "S-ABC123", "user_message": "x"})
    monkeypatch.setattr(vspec, "list_todos_for_spec", lambda sid: [{"description": "Add a count"}])
    import identity.approvers as ia
    owner = Approver(user_id="usr_o", role="owner", email="o@x.example", name="Nour", phone="",
                     primary_channel="web", tenant_id="t1")
    monkeypatch.setattr(ia, "list_approvers", lambda tid: [owner])
    _users(monkeypatch, {"web:usr_x": {"role": "tech_support", "name": "Support"}})
    sent = []

    async def fake_deliver(a, text="", **k):
        sent.append(text)
    monkeypatch.setattr(approver_delivery, "deliver", fake_deliver)
    out = asyncio.run(ph.hand_off(store, tenant_id="t1", phone="web:usr_x"))
    assert "Nour" in out and "S-ABC123" in out
    assert len(sent) == 1 and "approve S-ABC123" in sent[0] and "Add a count" in sent[0]
    assert store["data"]["plan_handoff"]["status"] == "pending"
    again = asyncio.run(ph.hand_off(store, tenant_id="t1", phone="web:usr_x"))
    assert "still waiting" in again and len(sent) == 1


def test_approver_reply_starts_the_waiting_plan(monkeypatch):
    from v2 import approval_reply_handler as arh
    from v2 import plan_handoff as ph
    monkeypatch.setattr(arh, "_resolve_user_id_by_phone", lambda phone, tid: "usr_o")
    monkeypatch.setattr(arh, "is_approver", lambda uid, tid: True)
    monkeypatch.setattr(arh, "find_pending_by_ref_code", lambda tid, ref: None)
    waiting = {"id": "s1"}
    monkeypatch.setattr(ph, "find_waiting", lambda tid, ref: waiting if ref == "S-ABC123" else None)
    seen = []

    async def fake_decide(orch, **k):
        seen.append(k)
        return "OK"
    monkeypatch.setattr(ph, "decide", fake_decide)

    async def noop(*a, **k):
        return None
    out = asyncio.run(arh.try_handle_approval_reply(phone="web:usr_o", text="approve S-ABC123", channel="web",
                                                    chat_id="c", tenant_id="t1", wa_send_func=noop,
                                                    orch=object()))
    assert out == "OK" and seen[0]["decision"] == "approved" and seen[0]["user_id"] == "usr_o"


def test_request_only_cannot_approve_by_typing_the_ref(monkeypatch):
    from v2 import approval_reply_handler as arh
    monkeypatch.setattr(arh, "_resolve_user_id_by_phone", lambda phone, tid: "usr_ts")
    monkeypatch.setattr(arh, "is_approver", lambda uid, tid: False)

    async def noop(*a, **k):
        return None
    out = asyncio.run(arh.try_handle_approval_reply(phone="web:usr_ts", text="approve S-ABC123", channel="web",
                                                    chat_id="c", tenant_id="t1", wa_send_func=noop,
                                                    orch=object()))
    assert out == arh._SECURITY_REJECT


def test_decide_approved_fires_the_plan_and_denied_cancels(monkeypatch):
    from v2 import plan_handoff as ph
    from v2.orchestration import feedback_window as fw
    from v2.orchestration import session_manager
    store = {"id": "s1", "phone": "web:usr_x", "tenant_id": "t1", "state": "spec_pending_approval",
             "channel": "web", "chat_id": "web:usr_x",
             "data": {"spec_id": "spec_1", "plan_handoff": {"status": "pending"}}}
    monkeypatch.setattr(session_manager, "get_session_by_id", lambda sid: dict(store))
    monkeypatch.setattr(session_manager, "update", lambda sid, **k: store.update(k))
    monkeypatch.setattr(session_manager, "reply_lang", lambda *a, **k: "en")
    closed = []
    monkeypatch.setattr(session_manager, "close", lambda sid, reason="": closed.append(reason))
    opened = []
    monkeypatch.setattr(fw, "open_window", lambda sid, **k: opened.append(k))
    monkeypatch.setattr(fw, "close_window", lambda sid: None)
    import v2.spec as vspec
    monkeypatch.setattr(vspec, "get_spec", lambda sid: {"id": sid, "ref_code": "S-ABC123"})
    spec_updates = []
    monkeypatch.setattr(vspec, "update_spec", lambda sid, **k: spec_updates.append(k))

    class Orch:
        def __init__(self):
            self.fired, self.sent = [], []

        async def _fire_pending_intent(self, session, tenant_id, ws, channel, chat_id):
            assert ph.may_approve(session["phone"], tenant_id, session)
            self.fired.append(session["id"])
            return "✅ Spec approved."

        async def wa_send(self, phone, text, channel, chat_id):
            self.sent.append((phone, text))
    o = Orch()
    out = asyncio.run(ph.decide(o, session=dict(store), decision="approved", user_id="usr_o", tenant_id="t1"))
    assert "Approved" in out and o.fired == ["s1"] and opened and opened[0]["action"] == "approve"
    assert store["data"]["plan_handoff"]["status"] == "approved"
    assert {"approved_by": "usr_o"} in spec_updates
    assert o.sent and o.sent[0][0] == "web:usr_x"

    store["data"]["plan_handoff"]["status"] = "pending"
    o2 = Orch()
    out = asyncio.run(ph.decide(o2, session=dict(store), decision="denied", user_id="usr_o", tenant_id="t1",
                                reason="not now"))
    assert "Turned down" in out and not o2.fired and closed == ["cancelled"]
    assert {"state": "cancelled"} in spec_updates and "not now" in o2.sent[0][1]
