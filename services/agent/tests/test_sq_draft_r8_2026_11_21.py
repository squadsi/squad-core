"""sq-draft r8 2026-11-21 — a for_each over a list nothing seeded is preceded by its create step.

spec_22aec792: owner-advisor-approve-once walked GET /api/advisor/sessions -> [] (no items to walk): it never creates a
session itself. Its sibling owner-advisor-draft (same actor, same list) does (POST /api/advisor/messages), so that
create step is borrowed and run first; the item it made is walked, never one an earlier journey left behind
.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from v2.journey import walk  # noqa: E402


class _Back:
    def __init__(self, creates=True):
        self.sessions = []
        self.approved = set()
        self.calls = []
        self.creates = creates

    def __call__(self, m, p, b=None, auth=True, *a, **kw):
        self.calls.append((m, p))
        if m == "GET" and p == "/api/advisor/sessions":
            return 200, list(reversed(self.sessions))     # newest first
        if m == "POST" and p == "/api/advisor/messages":
            if not self.creates:
                return 200, {}
            sid = 40 + len(self.sessions) + 1
            self.sessions.append({"id": sid, "title": f"draft {sid}"})
            return 200, {"sessionId": sid}
        if m == "POST" and p.endswith("/approve"):
            sid = int(p.split("/")[-2])
            if sid in self.approved:
                return 409, {"code": "ALREADY_APPROVED"}
            self.approved.add(sid)
            return 200, {"learningPathId": 7}
        return 404, {}


FE = {"from": "GET /api/advisor/sessions", "auth": True, "items": "$", "key": "id", "label": "title"}
MSG = {"kind": "api", "id": "msg", "method": "POST", "path": "/api/advisor/messages", "body": {"text": "hi"},
       "expect": {"status": [200]}}
APPROVE = {"kind": "api", "method": "POST", "path": "/api/advisor/sessions/{t.id}/approve"}


def _spec():
    return {"journeys": [
        {"id": "owner-advisor-draft", "actor": "owner", "for_each": FE, "steps": [
            {"kind": "ui", "id": "open", "page": "/", "front_not_built": True}, MSG,
            {**APPROVE, "id": "approve", "expect": {"status": [200]}}]},
        {"id": "owner-advisor-approve-once", "actor": "owner", "for_each": FE, "steps": [
            {**APPROVE, "id": "first", "expect": {"status": [200]}},
            {**APPROVE, "id": "again", "expect": {"status": [400, 409]}}]},
        {"id": "member-hidden", "actor": "member", "for_each": FE, "steps": [
            {**APPROVE, "id": "m", "expect": {"status": [403]}}]},
    ]}


def _ctx(http):
    return walk.Ctx(api_url="http://x", token="t", http=http, sleep=lambda s: None)


def test_borrowed_create_is_pure_and_same_actor_same_list_only():
    js = _spec()["journeys"]
    bid, pre = walk.borrowed_create(js[1], js)
    assert bid == "owner-advisor-draft" and [s["id"] for s in pre] == ["msg"]     # the screen is not set-up
    assert walk.borrowed_create(js[2], js) == ("", [])                             # member: other actor
    assert walk.borrowed_create(js[0], js[:1]) == ("", [])


def test_a_journey_that_never_creates_borrows_its_siblings_create_step_and_walks_a_fresh_item():
    back = _Back()
    rows = walk.run({"journeys": _spec()["journeys"][:2]}, _ctx(back))
    by = {r["journey"]: r for r in rows}
    assert by["owner-advisor-draft"]["ok"], by["owner-advisor-draft"]
    once = by["owner-advisor-approve-once"]
    assert once["ok"], once
    assert once["steps"][0]["id"].startswith("set-up from owner-advisor-draft")
    assert ("POST", "/api/advisor/sessions/42/approve") in back.calls       # its own fresh session, not 41
    assert back.calls.count(("POST", "/api/advisor/messages")) == 2


def test_still_empty_after_the_borrowed_create_names_it():
    rows = walk.run({"journeys": _spec()["journeys"][:2]}, _ctx(_Back(creates=False)))
    once = [r for r in rows if r["journey"] == "owner-advisor-approve-once"][0]
    assert not once["ok"] and once["failed_step"] == "for_each"
    assert "borrowed from journey owner-advisor-draft" in once["reason"]


def test_seeded_list_is_walked_as_before():
    back = _Back()
    back.sessions = [{"id": 9, "title": "seeded"}]
    rows = walk.run({"journeys": _spec()["journeys"][1:2]}, _ctx(back))
    assert rows[0]["key"] == "9" and ("POST", "/api/advisor/messages") not in back.calls


# ── 502 {"code": "AGENT_UNAVAILABLE"}: the back answered; the AI agent behind it is not on the local copy ──────────
from v2.journey import outbound as ob  # noqa: E402


def test_upstream_reason_reads_only_the_apps_own_unavailable_code():
    assert "AGENT_UNAVAILABLE" in ob.upstream_reason(502, '{"code": "AGENT_UNAVAILABLE"}')
    assert ob.upstream_reason(503, '{"error": "PAYMENTS_TIMEOUT"}')
    assert ob.upstream_reason(502, "<html>502 Bad Gateway</html>") == ""          # the back itself did not answer
    assert ob.upstream_reason(503, "Service Unavailable") == ""
    assert ob.upstream_reason(500, '{"code": "AGENT_UNAVAILABLE"}') == ""
    assert ob.upstream_reason(400, '{"code": "AGENT_UNAVAILABLE"}') == ""


def test_upstream_flag_off(monkeypatch):
    monkeypatch.setattr(ob, "upstream_enabled", lambda: False)
    assert ob.upstream_reason(502, '{"code": "AGENT_UNAVAILABLE"}') == ""


def test_agent_unavailable_is_not_checkable_and_the_row_goes_on():
    def back(m, p, b=None, auth=True, *a, **kw):
        if p == "/api/advisor/options":
            return 200, {"courses": []}
        if p == "/api/advisor/messages":
            return 502, {"code": "AGENT_UNAVAILABLE"}
        return 404, {}
    spec = {"journeys": [{"id": "owner-advisor-draft-to-path", "actor": "owner", "steps": [
        {"kind": "api", "id": "options", "method": "GET", "path": "/api/advisor/options", "expect": {"status": [200]}},
        {**MSG, "save": {"sessionId": "$.sessionId"}},
        {"kind": "api", "id": "detail", "method": "GET", "path": "/api/advisor/sessions/{sessionId}",
         "expect": {"status": [200]}}]}]}
    rows = walk.run(spec, _ctx(back))
    r = rows[0]
    assert r["ok"], r
    assert "not checkable on the local copy" in r["steps"][1]["detail"] and r["steps"][1].get("unreachable")
    assert r["steps"][2].get("unreachable") and "needs sessionId" in r["steps"][2]["detail"]
