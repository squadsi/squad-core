"""Loop Timeline persistence (operator-only, 2026-06-13).

The chain-walker and preflight self-heal loops already run; loop_trace
persists their iterations to loop_runs / loop_iterations for an admin
timeline. The non-negotiable contract: telemetry must NEVER raise into
the loop it observes, and must be a complete no-op when
loop-trace-enabled is off.

These pin both contracts (no DB needed — the flag-off path never touches
the DB, and the resilience test forces a DB error) plus source-pin the
wiring hooks so a refactor can't silently drop the telemetry.
"""
from __future__ import annotations

import inspect


# ── resilience: a DB failure must NEVER propagate ──────────────────────
def test_helpers_never_raise_on_db_error(monkeypatch):
    """Even with the flag ON and the DB cursor raising, none of the three
    helpers may propagate — telemetry must not break the loop."""
    import db

    def _boom(*a, **k):
        raise RuntimeError("db is down")

    monkeypatch.setattr(db, "get_cursor", _boom)

    from v2 import loop_trace as lt
    # start swallows → returns None
    rid = lt.start_loop_run(loop_type="preflight_build", spec_id="spec_x")
    assert rid is None
    # log/finish with a non-None id still swallow the DB error
    lt.log_loop_iteration("lr_fake", iteration_number=1, passed=False)
    lt.finish_loop_run("lr_fake", outcome="failed")
    # (no assertion needed — the test passes iff nothing raised)


def test_ids_from_cost_context_never_raises():
    from v2 import loop_trace as lt
    ids = lt._ids_from_cost_context()
    assert isinstance(ids, tuple) and len(ids) == 5


# ── source-pins: the wiring hooks must exist where they matter ─────────
def test_chain_walker_wires_loop_trace():
    """walk_chain must: start before the loop, log after the verdict,
    finish at the pass + failure return paths."""
    from v2 import chain_walker
    src = inspect.getsource(chain_walker.walk_chain)
    assert "loop_trace" in src
    assert "start_loop_run(loop_type=\"chain_walk\"" in src
    assert "log_loop_iteration(" in src
    # finish on success AND on the failure/exhaust paths
    assert src.count("finish_loop_run(") >= 3, (
        "expected finish_loop_run at success + non-recoverable + exhaust paths"
    )
    # the iteration log must sit AFTER the verdict is known (so passed is real)
    verdict_pos = src.index("last_verdict = verdict")
    log_pos = src.index("log_loop_iteration(")
    assert verdict_pos < log_pos


def test_preflight_wires_loop_trace():
    """_verify_with_ratchet must start the run, log per iteration, and
    finish on every return via the _lt_finish closure."""
    from agent.ci import preflight
    src = inspect.getsource(preflight._verify_with_ratchet)
    assert "start_loop_run(" in src
    assert "loop_type=\"preflight_build\"" in src
    assert "log_loop_iteration(" in src
    assert "def _lt_finish(" in src
    # every return path is covered — there are ~10 returns; the closure
    # must be called at least that many times minus the ones that share.
    assert src.count("_lt_finish(") >= 8, (
        "a preflight return path is missing its _lt_finish call"
    )


def test_preflight_run_threads_todo_idx():
    """run_preflight must accept todo_idx and pass it through."""
    from agent.ci import preflight
    sig = inspect.signature(preflight.run_preflight)
    assert "todo_idx" in sig.parameters
    src = inspect.getsource(preflight.run_preflight)
    assert "todo_idx=todo_idx" in src
    # _verify_with_ratchet also accepts it
    sig2 = inspect.signature(preflight._verify_with_ratchet)
    assert "todo_idx" in sig2.parameters


# ── WS3: per-todo preflight uses 2 iterations, threads todo_idx ────────
def test_per_todo_preflight_uses_two_iterations():
    """The per-todo executor preflight call must use max_iterations=2
    (WS3 speed lever) and pass todo_idx from pr_meta."""
    import claude_runner
    src = inspect.getsource(claude_runner)
    # The per-todo call site passes todo_idx from pr_meta and max_iterations=2.
    assert "todo_idx=(pr_meta or {}).get(\"todo_index\")" in src
    assert "max_iterations=2," in src
