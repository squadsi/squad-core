"""Risk #5 (2026-07-22): party matching keys on the STABLE todo_id first, so a
reorder/split/retry that shifts todo_idx can't repoint a contract at the wrong
todo (running repair on the wrong todo is worse than not running it)."""
import importlib

ff = importlib.import_module("v2.contracts.feedforward")


class TestPartyMatches:
    def test_todo_id_matches_despite_idx_shift(self):
        # Contract party authored at idx 0, but after a reorder the current
        # todo runs at idx 5 — the STABLE todo_id still binds them.
        party = {"project_id": "p", "todo_idx": 0, "todo_id": "todo_abc"}
        assert ff._party_matches(party, pid="p", tidx=5, tid="todo_abc") is True

    def test_todo_id_mismatch_does_not_match_even_if_idx_equal(self):
        # Different stable ids → NOT the same party, even if idx collides.
        party = {"project_id": "p", "todo_idx": 0, "todo_id": "todo_abc"}
        assert ff._party_matches(party, pid="p", tidx=0, tid="todo_xyz") is False

    def test_falls_back_to_idx_when_no_todo_id(self):
        # Legacy contracts carry only todo_idx — the (project, idx) path still works.
        party = {"project_id": "p", "todo_idx": 2}
        assert ff._party_matches(party, pid="p", tidx=2, tid="") is True
        assert ff._party_matches(party, pid="p", tidx=3, tid="") is False

    def test_id_path_needs_both_sides(self):
        # If only ONE side has a todo_id, fall back to idx (don't spuriously fail).
        party = {"project_id": "p", "todo_idx": 1}  # no todo_id
        assert ff._party_matches(party, pid="p", tidx=1, tid="todo_abc") is True

    def test_is_producer_and_consumer_use_it(self):
        c = {"producer": {"project_id": "p", "todo_idx": 0, "todo_id": "T0"},
             "consumers": [{"project_id": "q", "todo_idx": 1, "todo_id": "T1"}]}
        import v2.contracts.route_lock as rl
        assert ff._is_producer(c, "p", 9, "T0") is True     # reorder-proof
        assert rl._is_consumer(c, "q", 9, "T1") is True
        assert ff._is_producer(c, "p", 0, "Tzzz") is False  # wrong id
