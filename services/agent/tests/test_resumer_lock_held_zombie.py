"""spec_b2c7cb: its workspace was cleaned out mid contract-redo → the pipeline
task HUNG holding the per-spec Postgres SESSION advisory lock → the stall sweep's
`_try_spec_lock` failed every tick and `continue`d BEFORE the liveness gate could
run → the spec sat 'executing' for 3h with ZERO recovery events (silent zombie).

Fix: when the lock is held, don't skip blindly — force-recover ONLY a provably-
dead run (executing + no billed model call in the alive window + heartbeat frozen
past a hard ceiling). A live/slow spec bills costs → lock respected, untouched."""
from decimal import Decimal

from v2.orchestration.resumer import _should_break_stale_lock

_CEIL = 60


def test_decimal_frozen_min_is_accepted():
    # fable: the sweep query returns frozen_min; a Decimal (psycopg numeric) must
    # be accepted, else the whole branch is a silent no-op. SQL now casts ::float8
    # AND the helper accepts numbers.Number defensively.
    assert _should_break_stale_lock("executing", executor_alive=False,
                                    frozen_min=Decimal("75"), ceiling_min=_CEIL) is True
    assert _should_break_stale_lock("executing", executor_alive=False,
                                    frozen_min=Decimal("40"), ceiling_min=_CEIL) is False


def test_break_when_executing_dead_and_frozen_past_ceiling():
    # the spec_b2c7cb case: hung, no recent cost, frozen 180 min
    assert _should_break_stale_lock("executing", executor_alive=False,
                                    frozen_min=180, ceiling_min=_CEIL) is True


def test_do_not_break_when_executor_is_alive():
    # a live/slow run still billing model calls — never touch it (would double-run/kill)
    assert _should_break_stale_lock("executing", executor_alive=True,
                                    frozen_min=180, ceiling_min=_CEIL) is False


def test_do_not_break_before_the_hard_ceiling():
    # frozen but only 40 min — below the 60-min ceiling → let normal flow handle it
    assert _should_break_stale_lock("executing", executor_alive=False,
                                    frozen_min=40, ceiling_min=_CEIL) is False
    assert _should_break_stale_lock("executing", executor_alive=False,
                                    frozen_min=_CEIL, ceiling_min=_CEIL) is True  # at ceiling


def test_in_flight_statuses_break_but_terminal_do_not():
    # 2026-09-13: the lock is per-SPEC held by the one hung task, so ANY in-flight
    # row frozen past the ceiling proves the holder is dead — incl. `planning`
    # (spec_e1b0814a hung with milestones frozen in planning). Terminal/other
    # statuses are never force-broken.
    for st in ("executing", "planning", "pending", "intake"):
        assert _should_break_stale_lock(st, executor_alive=False,
                                        frozen_min=999, ceiling_min=_CEIL) is True, st
    for st in ("approved", "complete", "failed", "cancelled", ""):
        assert _should_break_stale_lock(st, executor_alive=False,
                                        frozen_min=999, ceiling_min=_CEIL) is False, st


def test_bad_frozen_value_is_safe_noop():
    assert _should_break_stale_lock("executing", executor_alive=False,
                                    frozen_min=None, ceiling_min=_CEIL) is False
    assert _should_break_stale_lock("executing", executor_alive=False,
                                    frozen_min="nope", ceiling_min=_CEIL) is False
