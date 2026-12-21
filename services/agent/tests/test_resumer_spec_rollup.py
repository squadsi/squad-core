"""Regression for the 2026-09-10 "spec hung in executing forever" gap.

_roll_up_specs_after_stall() flips a spec to a terminal state once all its
milestones are terminal. It used to run ONLY `if stats["marked_failed"]` — i.e.
only when the milestone stall-sweep had just failed something. A spec whose
milestones reached terminal status via NORMAL execution (spec_a2dbfe1c: one
milestone completed, the other self-failed needing user input) had no stalled
milestone for the sweep to catch, so marked_failed stayed 0 and the spec hung
in `executing` for 3h+ — invisible to the zombie sweep (its milestones weren't
stuck-executing, they were terminal).

Fix: run the rollup EVERY tick, guarded by a staleness check on the spec's
updated_at so it can never finalize a spec still actively dispatching
milestones (race guard).

File-level pins (resumer needs a live DB and uses 3.10+ unions that won't
import on the 3.9 venv), matching tests/test_revise_confirmation_wording.py.
"""
from __future__ import annotations

import os

_SRC = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "v2", "orchestration", "resumer.py",
)


def _src() -> str:
    with open(_SRC, encoding="utf-8") as fh:
        return fh.read()


def test_rollup_runs_every_tick_not_only_after_marked_failed():
    src = _src()
    assert "_roll_up_specs_after_stall()" in src
    assert 'if stats["marked_failed"]:\n        _roll_up_specs_after_stall()' not in src, (
        "the rollup is gated behind marked_failed again — specs whose "
        "milestones go terminal via normal execution will hang in 'executing' "
        "forever (2026-09-10 spec_a2dbfe1c)."
    )


def test_rollup_query_has_staleness_race_guard():
    src = _src()
    assert "s.updated_at < NOW() - interval '{_STALL_EXEC_MINUTES} minutes'" in src, (
        "the rollup query lost its staleness guard — running every tick "
        "without it could finalize a spec mid-dispatch (between milestone "
        "creation), prematurely terminating live work."
    )
