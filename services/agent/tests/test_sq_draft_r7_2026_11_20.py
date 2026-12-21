"""sq-draft r7 2026-11-20 — a for_each over what the journey itself creates is read after the create step; a row
made only of screens of a front the local copy does not build is "not checkable on the local copy" (shown, never
counted as a pass or a failure).

1. spec_22aec792: owner-advisor-draft walked GET /api/advisor/sessions BEFORE its own POST /api/advisor/messages
   created the session -> "[] (no items to walk)".
2. mainapp#7: member-renew-no-options-or-cancel-keeps-course had only Flutter screens (front not built) and was
   counted as a failure.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from v2.journey import verdict as vd  # noqa: E402
from v2.journey import walk  # noqa: E402


class _Back:
    def __init__(self, creates=True):
        self.sessions = []
        self.calls = []
        self.creates = creates

    def __call__(self, m, p, b=None, auth=True, *a, **kw):
        self.calls.append((m, p))
        if m == "GET" and p == "/api/advisor/sessions":
            return 200, list(self.sessions)
        if m == "POST" and p == "/api/advisor/messages":
            if self.creates:
                self.sessions.append({"id": 41, "title": "draft"})
            return 200, {"sessionId": 41}
        if m == "POST" and p.startswith("/api/advisor/sessions/"):
            return 200, {"ok": True}
        return 404, {}


def _advisor_spec():
    return {"journeys": [{
        "id": "owner-advisor-draft", "actor": "owner", "title": "draft",
        "for_each": {"from": "GET /api/advisor/sessions", "auth": True, "items": "$", "key": "id", "label": "title"},
        "steps": [
            {"kind": "api", "id": "msg", "method": "POST", "path": "/api/advisor/messages", "body": {"text": "hi"},
             "expect": {"status": [200]}},
            {"kind": "api", "id": "approve", "method": "POST", "path": "/api/advisor/sessions/{t.id}/approve",
             "expect": {"status": [200]}},
        ]}]}


def _ctx(http):
    return walk.Ctx(api_url="http://x", token="t", http=http, sleep=lambda s: None)


def test_for_each_over_what_the_journey_creates_is_read_after_the_create_step():
    back = _Back()
    rows = walk.run(_advisor_spec(), _ctx(back))
    assert len(rows) == 1 and rows[0]["ok"], rows
    assert ("POST", "/api/advisor/sessions/41/approve") in back.calls
    assert back.calls.index(("POST", "/api/advisor/messages")) < back.calls.index(
        ("POST", "/api/advisor/sessions/41/approve"))


def test_still_empty_after_the_create_step_fails_honestly():
    rows = walk.run(_advisor_spec(), _ctx(_Back(creates=False)))
    assert not rows[0]["ok"] and rows[0]["failed_step"] == "for_each"
    assert "even after the journey's own create step ran" in rows[0]["reason"]


def test_a_catalogue_for_each_with_no_create_step_still_fails_when_empty():
    spec = {"journeys": [{"id": "list", "actor": "owner", "for_each": {"from": "GET /api/advisor/sessions"},
                          "steps": [{"kind": "api", "id": "get", "method": "GET", "path": "/x/{t.id}"}]}]}
    rows = walk.run(spec, _ctx(_Back()))
    assert not rows[0]["ok"] and "no items to walk" in rows[0]["reason"]


def test_creates_before_item_is_pure():
    assert walk._creates_before_item(_advisor_spec()["journeys"][0])
    assert not walk._creates_before_item({"steps": [{"kind": "api", "method": "GET", "path": "/a/{t.id}"},
                                                    {"kind": "api", "method": "POST", "path": "/b"}]})


def _unbuilt_spec():
    ui = {"kind": "ui", "page": "options", "front_not_built": True, "repo": "mainapp", "stack": "Flutter app"}
    return {"journeys": [
        {"id": "only-screens", "actor": "member", "steps": [{**ui, "id": "a"}, {**ui, "id": "b"}]},
        {"id": "api-and-screen", "actor": "owner", "steps": [
            {"kind": "api", "id": "get", "method": "GET", "path": "/api/advisor/sessions", "expect": {"status": [200]}},
            {**ui, "id": "c"}]}]}


def test_a_row_of_only_unbuilt_screens_is_not_checkable_and_not_counted():
    rows = walk.run(_unbuilt_spec(), _ctx(_Back()))
    by = {r["journey"]: r for r in rows}
    assert by["only-screens"].get("not_checkable") and by["only-screens"]["ok"], by
    assert by["api-and-screen"]["ok"] and not by["api-and-screen"].get("not_checkable")
    s = vd.summarize(rows)
    assert (s["passed"], s["items"], s["not_checkable"], s["status"]) == (1, 1, 1, vd.PASSED)
    rec = {"status": vd.PASSED, "rows": rows}
    assert "not checkable on the local copy" in vd.card_line(rec)
    assert "not checkable on the local copy" in vd.table(rows, rec)
