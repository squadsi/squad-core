"""read-first ON CONCLUDE — force a source read before an EARLY zero-read block.

SISA 2026-09-14 (spec_75851215b9984f3a, Example certificate-download milestone):
the planner ended `partial_success` because one milestone blocked terminally with

    "I was cut off before making any tool calls in this session — I have not read
     `cuz-courses-list.component.ts` … so I cannot name the exact endpoint …
     without fabricating code … I am not willing to guess."

The three existing read-first nets all missed it:
  * `should_force_read` fires only near the round budget AND needs
    total_tool_calls>0 — a planner that gives up on round 0-1 with ZERO tool
    calls escapes it at every round.
  * the engine's refusal-recovery seam matches only a narrow substring allowlist
    ("I don't have the actual code" …) — this phrasing matched none of it.

`should_force_read_on_conclude` is the phrasing-independent structural net: a
FREE-TEXT (non-submit) planning/analysis conclusion with zero code exposure gets
ONE forced source read. This pins the pure predicate + the honest message.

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


class TestShouldForceReadOnConclude(unittest.TestCase):
    def test_fires_on_zero_exposure_planning_freetext_conclusion(self):
        # THE defect: planning stage, zero code seen, not yet forced, no submit.
        self.assertTrue(
            _prf.should_force_read_on_conclude(
                0, False, task_type="planning", submit_tool_called=False,
            )
        )

    def test_fires_regardless_of_round_or_tool_count(self):
        # No round / tool-count args at all — an EARLY conclusion (round 0-1,
        # zero tool calls) is exactly the case should_force_read can't see.
        self.assertTrue(
            _prf.should_force_read_on_conclude(0, False, task_type="analysis")
        )

    def test_not_when_code_already_seen(self):
        self.assertFalse(
            _prf.should_force_read_on_conclude(1, False, task_type="planning")
        )

    def test_not_when_already_forced(self):
        # One-shot: the in-loop gate or a prior conclude-force already fired.
        self.assertFalse(
            _prf.should_force_read_on_conclude(0, True, task_type="planning")
        )

    def test_not_when_submit_plan_was_called(self):
        # Healthy protocol path: a plan grounded in injected preread submits with
        # zero in-run tool calls — must NOT be taxed. The submit-JSON BLOCKED
        # path is owned by the pipeline's read-first recovery trigger instead.
        self.assertFalse(
            _prf.should_force_read_on_conclude(
                0, False, task_type="planning", submit_tool_called=True,
            )
        )

    def test_not_for_execution_stage(self):
        # Execution mutates and has different completion semantics — excluded.
        self.assertFalse(
            _prf.should_force_read_on_conclude(0, False, task_type="execution")
        )

    def test_not_for_ask_or_unknown_stage(self):
        self.assertFalse(
            _prf.should_force_read_on_conclude(0, False, task_type="ask")
        )
        self.assertFalse(
            _prf.should_force_read_on_conclude(0, False, task_type="")
        )

    def test_case_and_whitespace_insensitive_stage(self):
        self.assertTrue(
            _prf.should_force_read_on_conclude(0, False, task_type="  Planning ")
        )


class TestForceReadOnConcludeMessage(unittest.TestCase):
    def test_message_exists_and_is_honest(self):
        # The whole point of a separate constant: it must NOT claim the budget is
        # spent (false at round 0-1) the way FORCE_READ_MESSAGE does.
        msg = _prf.FORCE_READ_ON_CONCLUDE_MESSAGE
        self.assertIsInstance(msg, str)
        self.assertTrue(len(msg) > 100)
        self.assertNotIn("used most of your investigation budget", msg)
        # Still carries the same concrete read guidance.
        self.assertIn("atlas_endpoint", msg)
        self.assertIn("read_file", msg)

    def test_exported(self):
        self.assertIn("should_force_read_on_conclude", _prf.__all__)
        self.assertIn("FORCE_READ_ON_CONCLUDE_MESSAGE", _prf.__all__)


if __name__ == "__main__":
    unittest.main()
