"""planner_read_first — force a source read before the planner exhausts blind.

2026-09-11: the #1 spec-death is the planner burning its whole budget having seen
ZERO code, then blocking. This pins the pure gate: count code EXPOSURE broadly
(read_file family + atlas-with-body), and force a read ONLY when near budget with
zero exposure — late, bounded, and never on a planner that read early.

Loaded by file path (pure module; keeps the v2 __init__ chain out under 3.9).
"""
import importlib.util
import os
import unittest

_P = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "v2", "agents", "planner_read_first.py",
)
_spec = importlib.util.spec_from_file_location("planner_read_first", _P)
_prf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_prf)


class _TR:
    def __init__(self, name, result):
        self.name = name
        self.result = result


class TestRoundExposure(unittest.TestCase):
    def test_counts_read_file_with_body(self):
        trs = [_TR("read_file", "x" * 300), _TR("read_full_file", "y" * 500)]
        self.assertEqual(_prf.round_exposure(trs), 2)

    def test_counts_atlas_with_body(self):
        self.assertEqual(_prf.round_exposure([_TR("atlas_endpoint", "z" * 400)]), 1)

    def test_ignores_short_results(self):
        # an empty/"not found" read is a miss, not exposure
        self.assertEqual(_prf.round_exposure([_TR("read_file", "not found")]), 0)

    def test_ignores_non_exposure_tools(self):
        self.assertEqual(_prf.round_exposure([_TR("search_codebase", "a" * 900)]), 0)

    def test_atlas_miss_note_is_not_exposure(self):
        # A long atlas MISS payload (~500-char JSON with "atlas_miss": true) must
        # NOT count as code seen — otherwise one missed atlas_lookup lets the
        # planner block blind while every exposure gate stays silent (fable
        # 2026-09-14). Both JSON and repr serialisations are rejected.
        miss_json = '{"count": 0, "atlas_miss": true, "note": "' + "n" * 400 + '"}'
        miss_repr = "{'count': 0, 'atlas_miss': True, 'note': '" + "n" * 400 + "'}"
        self.assertEqual(_prf.round_exposure([_TR("atlas_lookup", miss_json)]), 0)
        self.assertEqual(_prf.round_exposure([_TR("atlas_lookup", miss_repr)]), 0)

    def test_auth_error_stub_is_not_exposure(self):
        stub = "AUTH_ERROR_DO_NOT_PROCEED: " + "x" * 400
        self.assertEqual(_prf.round_exposure([_TR("read_file", stub)]), 0)

    def test_real_atlas_body_still_counts_alongside_a_miss(self):
        # A genuine hit is still exposure even when a miss is also present.
        miss = '{"atlas_miss": true, "note": "' + "n" * 300 + '"}'
        real = "public class CoursesController { " + "c" * 400 + " }"
        self.assertEqual(
            _prf.round_exposure([_TR("atlas_lookup", miss), _TR("read_file", real)]), 1
        )

    def test_empty(self):
        self.assertEqual(_prf.round_exposure([]), 0)
        self.assertEqual(_prf.round_exposure(None), 0)


class TestShouldForceRead(unittest.TestCase):
    def test_fires_near_budget_with_zero_exposure(self):
        # round 12 of 14, tools called, no code seen, not yet forced
        self.assertTrue(_prf.should_force_read(0, 8, 12, 14, False))

    def test_not_when_code_seen(self):
        self.assertFalse(_prf.should_force_read(1, 8, 13, 14, False))

    def test_not_when_already_forced(self):
        self.assertFalse(_prf.should_force_read(0, 8, 13, 14, True))

    def test_not_too_early(self):
        # round 3 of 14 — the model may still read on its own; don't nag
        self.assertFalse(_prf.should_force_read(0, 4, 3, 14, False))

    def test_not_when_no_tools_yet(self):
        self.assertFalse(_prf.should_force_read(0, 0, 13, 14, False))


class TestForceMessage(unittest.TestCase):
    def test_message_points_at_real_actions(self):
        m = _prf.FORCE_READ_MESSAGE
        assert "atlas_endpoint" in m
        assert "read_file" in m or "read_full_file" in m
        assert "cannot produce a plan" in m.lower() or "cannot produce a plan" in m


class TestPlanConfabulatedNoGrounding(unittest.TestCase):
    """A NON-empty plan written with ZERO grounding (no tool reads, no pre-read) has
    confabulated paths — must trigger recovery. 2026-09-17 durable-root gap fix."""

    def test_confabulated_when_files_but_no_reads_and_no_preread(self):
        assert _prf.plan_confabulated_no_grounding(
            0, preread_injected=False, plan_has_files=True) is True

    def test_healthy_preread_grounded_plan_is_not_confabulated(self):
        # grounded entirely in injected pre-read → code_exposure 0 is LEGITIMATE
        assert _prf.plan_confabulated_no_grounding(
            0, preread_injected=True, plan_has_files=True) is False

    def test_read_source_via_tools_is_not_confabulated(self):
        assert _prf.plan_confabulated_no_grounding(
            5, preread_injected=False, plan_has_files=True) is False

    def test_empty_plan_is_not_this_class(self):
        # an EMPTY plan (no files) is owned by the empty-plan classifier, not this
        assert _prf.plan_confabulated_no_grounding(
            0, preread_injected=False, plan_has_files=False) is False

    def test_defensive_on_none_exposure(self):
        assert _prf.plan_confabulated_no_grounding(
            None, preread_injected=False, plan_has_files=True) is True  # None → 0


if __name__ == "__main__":
    unittest.main()
