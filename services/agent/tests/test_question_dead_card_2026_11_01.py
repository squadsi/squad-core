"""2026-11-01 (Alex, ini_677e5dfb8a es94): the planner's 13:55 question was deduped
into decision #408, whose cards had been closed in place as a duplicate («🔁 مكرر»,
step_watch.close_cards — the decision row stays 'proposed' because Squad may not
change an owner question's status). step_watch recorded it as asked and the
question never reached Alex. A question with only closed cards must not absorb a
new ask; one with an open card, or not shown yet (queued), still does.
"""
from __future__ import annotations

import contextlib

from initiatives import store


def _cur(monkeypatch, row):
    executed = []

    class Cur:
        def __init__(self):
            self.row = None

        def execute(self, sql, params=None):
            executed.append(" ".join(sql.split()))
            if "FROM decision_log d" in sql:
                self.row = row
            elif "insert" in sql.lower() or "RETURNING" in sql:
                self.row = {"id": 512}
            else:
                self.row = None

        def fetchone(self):
            return self.row

    @contextlib.contextmanager
    def cur():
        yield Cur()

    class D:
        get_cursor = staticmethod(cur)
    monkeypatch.setattr(store, "_db", lambda: D)
    return executed


def test_dedupe_query_skips_questions_whose_cards_were_all_closed(monkeypatch):
    executed = _cur(monkeypatch, {"id": 239})
    did, created = store.open_question_once(
        tenant_id="t", initiative_id="ini_1", question="q", snapshot={},
        subject_kind="epic_spec", subject_key="94")
    assert (did, created) == (239, False)
    sel = next(s for s in executed if "FROM decision_log d" in s)
    # dead = has a superseded card AND no open card; queued (no card yet) still dedupes
    assert "u.state = 'superseded'" in sel and "u.state = 'open'" in sel
    assert "AND NOT (EXISTS" in sel and "AND NOT EXISTS" in sel
    assert executed[0].startswith("SELECT pg_advisory_xact_lock")


def test_a_dead_card_gets_a_new_question_not_a_silent_dedupe(monkeypatch):
    executed = _cur(monkeypatch, None)          # the only 'proposed' row (#408) is dead -> no match
    monkeypatch.setattr(store, "_require", lambda cur, t, i: None)
    monkeypatch.setattr(store, "insert_decision", lambda cur, **k: 512)
    did, created = store.open_question_once(
        tenant_id="t", initiative_id="ini_1", question="q", snapshot={},
        subject_kind="epic_spec", subject_key="94")
    assert (did, created) == (512, True)
    assert any(s.startswith("UPDATE decision_log SET subject_kind") for s in executed)
