"""test_epic_owner_projects — the M3.1 identity no-op fix (fable FATAL).

A headless epic session (phone="epic:<epic>:<spec>") has no membership of its own,
so it must resolve projects via the epic's OWNER (epics.created_by) — else spec-gen
is closed "no projects" before it runs. These pin the routing + delegation without
a real DB.
"""
import identity.resolver as R


class _Cur:
    def __init__(self, row):
        self._row = row

    def execute(self, *a, **k):
        pass

    def fetchone(self):
        return self._row

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _patch_cursor(monkeypatch, row):
    class _DB:
        @staticmethod
        def get_cursor():
            return _Cur(row)
    monkeypatch.setattr(R, "db", _DB)


def test_non_epic_phone_not_routed(monkeypatch):
    # a normal phone must take the normal membership path, never the epic branch
    monkeypatch.setattr(R, "get_user_projects", lambda p: {})
    monkeypatch.setattr(R, "load_json", lambda k: {})
    assert R.get_tenant_scoped_projects("+90123", "t1") == {}


def test_epic_phone_delegates_to_owner(monkeypatch):
    _patch_cursor(monkeypatch, {"created_by": "owner-phone", "tenant_id": "t1"})
    seen = {}

    def fake_scoped(phone, tenant_id):
        # the recursion for the OWNER — record + return a sentinel project set
        if phone == "owner-phone":
            seen["phone"] = phone
            seen["tenant"] = tenant_id
            return {"p1": {"id": "p1"}}
        return R.__wrapped_original(phone, tenant_id)

    # route the epic phone through the real function → it must call fake_scoped
    monkeypatch.setattr(R, "_epic_owner_projects",
                        lambda phone, tid: fake_scoped("owner-phone", tid or "t1"))
    out = R.get_tenant_scoped_projects("epic:5:9", "t1")
    assert out == {"p1": {"id": "p1"}}
    assert seen["phone"] == "owner-phone" and seen["tenant"] == "t1"


def test_epic_owner_projects_bad_phone_is_empty():
    assert R._epic_owner_projects("not-an-epic", "t1") == {}


def test_epic_owner_projects_missing_epic_is_empty(monkeypatch):
    _patch_cursor(monkeypatch, None)          # no epic row
    assert R._epic_owner_projects("epic:9:9", "t1") == {}


def test_epic_owner_projects_delegates_with_owner(monkeypatch):
    _patch_cursor(monkeypatch, {"created_by": "founder", "tenant_id": "tX"})
    captured = {}
    monkeypatch.setattr(R, "get_tenant_scoped_projects",
                        lambda phone, tid: captured.update(phone=phone, tid=tid) or {"ok": 1})
    out = R._epic_owner_projects("epic:3:7", "")   # empty tenant → fall back to epic's
    assert out == {"ok": 1}
    assert captured["phone"] == "founder" and captured["tid"] == "tX"
