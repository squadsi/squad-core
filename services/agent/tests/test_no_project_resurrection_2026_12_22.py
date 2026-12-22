"""pytest #14853 runs 3/4 (2026-12-22): a DELETEd project came back — «add project» 2 s later wrote the whole cached
load_json("projects") dict back through save_json, which re-created every row it did not find (the deleted one, with its
old created_at). It was re-indexed, charged, and its repo cloned twice by the journey check."""
from __future__ import annotations

from datetime import datetime, timezone

import db
from identity import resolver


def _fake_db(monkeypatch, rows):
    created, updated = [], []
    monkeypatch.setattr(db, "get_project", lambda pid: rows.get(pid))
    monkeypatch.setattr(db, "create_project", lambda d: created.append(d) or d)
    monkeypatch.setattr(db, "update_project", lambda pid, d: updated.append(pid) or d)
    return created, updated


def test_save_json_never_recreates_a_project_deleted_meanwhile(monkeypatch):
    live = {"proj_live": {"id": "proj_live", "name": "a"}}
    created, updated = _fake_db(monkeypatch, live)
    stale = {"proj_live": {"id": "proj_live", "name": "a", "created_at": datetime(2026, 12, 22, tzinfo=timezone.utc)},
             "proj_gone": {"id": "proj_gone", "name": "pytest",
                           "created_at": datetime(2026, 12, 22, 10, 47, tzinfo=timezone.utc)},
             "proj_new": {"name": "new", "created_at": "2026-12-22T15:00:00+00:00"}}
    resolver.save_json("projects", stale)
    assert updated == ["proj_live"]
    assert [c["id"] for c in created] == ["proj_new"]          # a new one (no DB created_at) is still created


def test_add_project_inserts_only_the_new_project(monkeypatch, tmp_path):
    from admin import commands
    created, updated = _fake_db(monkeypatch, {})
    monkeypatch.setattr(commands, "load_json", lambda name: {"proj_gone": {"id": "proj_gone", "name": "pytest"}})
    monkeypatch.setattr(commands, "save_json", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no bulk write")))
    monkeypatch.setattr(commands, "init_project_workspace", lambda *a, **k: None)

    class _Cur:
        def execute(self, *a, **k):
            return None

        def fetchall(self):
            return []

        def fetchone(self):
            return None

    class _Ctx:
        def __enter__(self):
            return _Cur()

        def __exit__(self, *a):
            return False
    monkeypatch.setattr(db, "get_cursor", lambda: _Ctx())
    commands.add_project("proj_new", "pytest", {"pytest": "pytest-dev/pytest"}, [], [], "default", "tenant_default")
    assert [c["id"] for c in created] == ["proj_new"] and not updated
