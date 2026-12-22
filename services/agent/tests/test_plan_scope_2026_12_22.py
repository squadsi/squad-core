"""pytest #14853 run 2 (2026-12-22): plan scope (no unrelated project), commit types for test / docs todos, no empty
«Done when», no Arabic tail for an English reader, an honest project DELETE."""
from __future__ import annotations

import contextlib
import types

import pytest

import branding
from v2 import route_target as rt
from v2.audience import repair_done_when

PROJECTS = {"proj_py": {"name": "pytest", "repos": {"pytest": "pytest-dev/pytest"}},
            "proj_sb": {"name": "sandbox", "repos": {"app": "squadsi/sandbox"}}}
LONG_REQ = ("Expose FixtureFunctionDefinition as part of the public API (pytest issue #14853). " * 30
            + "mypy must keep passing on pytest's own code.")


def test_mentioned_projects_works_for_long_requests():
    assert len(LONG_REQ) > rt.NAMED_MAX_CHARS
    assert rt.named_projects(LONG_REQ, PROJECTS) == []          # the strict «named» rule stays capped
    assert rt.mentioned_projects(LONG_REQ, PROJECTS) == ["proj_py"]


def test_scope_to_request():
    assert rt.scope_to_request(["proj_py", "proj_sb"], [], ["proj_py"]) == (["proj_py"], ["proj_sb"])
    assert rt.scope_to_request(["proj_py", "proj_sb"], [], []) == (["proj_py", "proj_sb"], [])
    assert rt.scope_to_request(["proj_sb"], [], ["proj_py"]) == (["proj_sb"], [])   # nothing to anchor on
    assert rt.scope_to_request(["proj_py", "proj_sb"], ["proj_py"], ["proj_py"]) == (["proj_py"], ["proj_sb"])


def test_decide_drops_the_unrelated_sandbox_project():
    report = types.SimpleNamespace(affected_project_ids={"proj_py", "proj_sb"}, self_check_confidence=90,
                                   self_check_threshold=70, empirical_confidence=None, confidence=0.9)
    route, upd = rt.decide(text=LONG_REQ, report=report, data={}, projects=PROJECTS, answered=None)
    assert upd["discovery_affected_project_ids"] == ["proj_py"]
    assert route["scoped_out_pids"] == ["proj_sb"]


@pytest.mark.parametrize("todo,expected", [
    ({"description": "Extend testing/typing_checks.py with assert_type checks", "data": {"todo_type": "code_change"}},
     "test"),
    ({"description": "Document it in doc/en/reference/reference.rst, drop the entry in doc/en/conf.py and add "
                     "changelog/14853.feature.rst", "data": {"todo_type": "code_change"}}, "docs"),
    ({"description": "Expose it in src/pytest/__init__.py (R = TypeVar('R', default=Any), e.g. this)",
      "data": {"todo_type": "code_change"}}, ""),
    ({"description": "Add overloads to fixture()", "data": {"todo_type": "code_change"}}, ""),
    ({"data": {"todo_type": "code_change", "touches_files_glob": ["tests/test_a.py", "tests/conftest.py"]}}, "test"),
    ({"data": {"todo_type": "code_change", "touches_files_glob": ["src/a.py", "tests/test_a.py"]}}, ""),
    ({"data": {"todo_type": "test_update"}}, "test"),
    ({"data": {"todo_type": "config_change"}}, ""),
])
def test_commit_type_for_test_and_docs_todos(todo, expected):
    assert branding.todo_commit_type(todo) == expected


def test_commit_type_reads_the_todo_row(monkeypatch):
    from v2.orchestration import spec_pipeline as sp
    row = {"description": "Extend testing/typing_checks.py", "data": {"todo_type": "code_change"}}

    class Cur:
        def execute(self, *a):
            pass

        def fetchone(self):
            return row

    import db
    monkeypatch.setattr(db, "get_cursor", lambda: contextlib.nullcontext(Cur()))
    assert sp._commit_type_for({"todo_id": "t1", "title": "Add typing checks"}) == "test"
    assert branding.commit_subject("Add assert_type checks", sp._commit_type_for({"todo_id": "t1"})) \
        .startswith("test(squad): ")


def test_done_when_is_never_empty():
    card = ("  3. 🛠️ Add typing checks for the public FixtureFunctionDefinition type — pytest\n"
            "     Done when.\n"
            "  4. 🛠️ Document the public type — pytest\n"
            "     Done when: doc contains autoclass pytest.FixtureFunctionDefinition(), the.")
    out = repair_done_when(card).splitlines()
    assert out[1] == ("     Done when: «Add typing checks for the public FixtureFunctionDefinition type» is in place "
                      "and its checks pass.")
    assert out[3].endswith("FixtureFunctionDefinition().")


def test_owner_card_derives_a_missing_criterion():
    from v2.orchestration import spec_approval_ui as ui
    todos = [{"description": "Extend the typing checks", "acceptance": "",
              "data": {"title": "Add typing checks", "done_when": "", "todo_type": "code_change"}}]
    out = ui._format_owner_card({"id": "s", "title": "x", "analysis": {}}, todos, {"p": {"name": "pytest"}})
    assert "Done when: «Add typing checks» is in place and its checks pass." in out


def test_keepalive_has_no_arabic_tail_for_english():
    from v2.orchestration.spec_orchestrator import _localize
    en = _localize("spec_still_drafting", "en", "x")
    assert en == "⏳ Still drafting your plan — I'll send it here shortly."
    assert not any("\u0600" <= ch <= "\u06ff" for ch in en)
    assert any("\u0600" <= ch <= "\u06ff" for ch in _localize("spec_still_drafting", "ar", "x"))
    assert "·" not in _localize("spec_cancelled_drafting", "en", "x")


class _Cur:
    def __init__(self, rows):
        self.rows, self.sql, self.rowcount = rows, [], 0

    def execute(self, sql, args=None):
        self.sql.append(sql.split()[0] + " " + " ".join(sql.split()[1:3]))
        if sql.startswith("DELETE FROM projects"):
            self.rowcount = self.rows


@contextlib.contextmanager
def _cursor(cur, committed):
    try:
        yield cur
        committed.append(True)
    except Exception:
        committed.append(False)
        raise


def test_delete_project_is_honest_and_atomic(monkeypatch):
    import db
    monkeypatch.setattr(db, "get_project", lambda pid: {"id": pid, "tenant_id": "t1"})
    monkeypatch.setattr(db, "_cache_invalidate", lambda *a: None)
    cur, committed = _Cur(0), []
    monkeypatch.setattr(db, "get_cursor", lambda: _cursor(cur, committed))
    assert db.delete_project("p1") is False
    assert committed == [False]                       # rolled back: the index rows stay with the row
    assert not any("index_meta" in s for s in cur.sql)
    cur, committed = _Cur(1), []
    monkeypatch.setattr(db, "get_cursor", lambda: _cursor(cur, committed))
    monkeypatch.setattr(db, "get_project", lambda pid: {"id": pid, "tenant_id": ""})
    assert db.delete_project("p1") is True and committed == [True]
    assert any("index_meta" in s for s in cur.sql)


def test_remove_project_never_says_deleted_when_the_row_stays(monkeypatch):
    from admin import commands
    monkeypatch.setattr(commands.db, "get_project", lambda pid: {"id": pid, "name": "pytest"})
    monkeypatch.setattr(commands.db, "delete_project", lambda pid: False)
    assert commands.remove_project("p1").startswith("❌")
    monkeypatch.setattr(commands.db, "delete_project", lambda pid: True)
    monkeypatch.setattr(commands.db, "get_by_id", lambda t, pid: {"id": pid})
    assert commands.remove_project("p1").startswith("❌")
    monkeypatch.setattr(commands.db, "get_by_id", lambda t, pid: None)
    assert commands.remove_project("p1") == "✅ Project *pytest* deleted"


def test_journey_clones_only_the_request_projects():
    from v2.journey.run import only_affected
    rows = [("pytest-dev/pytest", "main", "proj_py"), ("squadsi/sandbox", "main", "proj_sb")]
    assert only_affected(rows, [], {"proj_py"}) == [rows[0]]
    assert only_affected(rows, [{"url": "local://pytest-dev/pytest/pull/1"}], set()) == [rows[0]]
    assert only_affected(rows, [], set()) == rows


class _RowCur:
    def __init__(self, row):
        self.row = row

    def execute(self, *_a, **_k):
        return None

    def fetchone(self):
        return self.row


def _cursor_returning(row):
    @contextlib.contextmanager
    def _cm(*_a, **_k):
        yield _RowCur(row)
    return _cm


def test_indexing_job_of_a_deleted_project_is_skipped(monkeypatch):
    import asyncio

    import db
    from job_queue import project_guard, worker
    monkeypatch.setattr(db, "get_cursor", _cursor_returning(None))
    assert project_guard.project_gone("proj_gone") is True
    out = asyncio.run(worker.run_indexing({}, "proj_gone", {"repos": {"a": "o/a"}}, []))
    assert out == {"skipped": "project_deleted"}
    monkeypatch.setattr(db, "get_cursor", _cursor_returning({"?column?": 1}))
    assert project_guard.project_gone("proj_here") is False


def test_project_lookup_failure_never_skips(monkeypatch):
    import db
    from job_queue import project_guard

    def _boom(*_a, **_k):
        raise RuntimeError("db down")
    monkeypatch.setattr(db, "get_cursor", _boom)
    assert project_guard.project_gone("proj_x") is False


def test_reindex_stuck_rechecks_the_row_before_enqueueing():
    import inspect

    from job_queue import worker
    src = inspect.getsource(worker.reindex_stuck_projects)
    assert src.index("project_gone(pid)") < src.index("enqueue_indexing(pid")
