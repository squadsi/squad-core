"""test_redgreen_cleanup_race — SISA 2026-09-30 (owner: finalize).

DEFECT (completed_unverified flood, self-backlog top fresh cluster, 20 recent):
prod runs redgreen-verify apply but reproduce-verify off. The red→green
verify probe is fire-and-forget (scheduled at todo-success, reads the project
checkout on a background thread). Finalize's "PR done === delete" cleanup deletes
that checkout the instant the PR opens — deferral was gated ONLY on
reproduce-verify (off), so the slow probe reliably lost the race → "checkout
gone" → summary=None → _record_proof_tier records `unverified` → every completed
todo surfaced as completed_unverified.

FIX: defer the checkout cleanup while red→green is on too, and drain THIS spec's
in-flight probes (bounded) before deleting — new module v2/agents/redgreen_drain
so the fix stays out of the frozen finalize god-function.

Two layers of proof:
  * behavioral — the new drain helper filters by spec, is bounded, never raises.
  * source/AST — the finalize wiring actually defers-on-redgreen and drains
    BEFORE the cleanup loop (pollution-immune, mirrors
    test_reproduce_verify_resurrection.py).

RED on main: the module + the wiring symbols do not exist.
"""
import ast
import asyncio
import pathlib

_AGENT = pathlib.Path(__file__).resolve().parents[1]
_V2 = (_AGENT / "v2" / "orchestration" / "spec_pipeline_v2.py").read_text()


def _fn(name: str) -> str:
    for node in ast.walk(ast.parse(_V2)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return ast.get_source_segment(_V2, node)
    raise AssertionError(f"{name} not found")


# ── behavioural: the new drain helper ────────────────────────────────────────
def test_defer_cleanup_enabled_returns_bool_never_raises():
    from v2.agents.redgreen_drain import defer_cleanup_enabled
    assert isinstance(defer_cleanup_enabled(), bool)


def test_drain_noops_on_empty_inputs():
    from v2.agents.redgreen_drain import drain
    # empty spec id or no tasks → returns immediately, no raise
    asyncio.run(asyncio.wait_for(drain(None, "spec_x"), timeout=1))
    asyncio.run(asyncio.wait_for(drain([], "spec_x"), timeout=1))
    asyncio.run(asyncio.wait_for(drain([object()], ""), timeout=1))


def test_drain_skips_other_specs_probes():
    """A probe tagged for a DIFFERENT spec must never be awaited — else one
    spec's finalize blocks on another spec's (up to 15-min) probe."""
    from v2.agents.redgreen_drain import SPEC_TAG, drain

    async def _run():
        never = asyncio.Event()
        other = asyncio.create_task(never.wait())
        setattr(other, SPEC_TAG, "spec_OTHER")
        try:
            # timeout=30 would hang for 30s IF the filter were wrong; wait_for at
            # 1s proves drain returned immediately (no matching pending task).
            await asyncio.wait_for(drain([other], "spec_TARGET", timeout=30), timeout=1)
        finally:
            other.cancel()
            try:
                await other
            except asyncio.CancelledError:
                pass

    asyncio.run(_run())


def test_drain_waits_bounded_for_this_specs_probe():
    """A probe tagged for THIS spec is awaited, but only up to the timeout —
    never cancels it, never hangs finalize."""
    from v2.agents.redgreen_drain import SPEC_TAG, drain

    async def _run():
        never = asyncio.Event()
        mine = asyncio.create_task(never.wait())
        setattr(mine, SPEC_TAG, "spec_TARGET")
        try:
            # matching + still pending → drain waits ~0.15s then returns; wait_for
            # at 3s proves it is bounded (does not hang on the never-set event).
            await asyncio.wait_for(drain([mine], "spec_TARGET", timeout=0.15), timeout=3)
            assert not mine.done(), "drain must NOT cancel the probe"
        finally:
            mine.cancel()
            try:
                await mine
            except asyncio.CancelledError:
                pass

    asyncio.run(_run())


def test_finalize_defers_cleanup_when_redgreen_on():
    body = _fn("_finalize_per_todo_pipeline_v2_body")
    assert "from v2.agents import redgreen_drain as _rgd" in body
    # the defer flag is now the UNION of reproduce-verify and red→green — the bug
    # was that ONLY reproduce-verify (off in prod) gated deferral, so with
    # red→green on the checkout was deleted before its probe could read it.
    assert "_rgd.defer_cleanup_enabled()" in body
    i_defer = body.find("_rgd.defer_cleanup_enabled()")
    i_flag = body.find("_rv_defer_cleanup =")
    assert 0 <= i_flag < i_defer, "redgreen must fold INTO the _rv_defer_cleanup flag"


def test_finalize_drains_probes_before_deleting_checkout():
    body = _fn("_finalize_per_todo_pipeline_v2_body")
    assert "_rgd.drain(_REDGREEN_TASKS" in body
    i_drain = body.find("_rgd.drain(_REDGREEN_TASKS")
    i_cleanup = body.find("for _defer_spec, _defer_pid in _deferred_ws_cleanup:")
    assert 0 < i_drain < i_cleanup, "probes must drain BEFORE the checkout cleanup loop"
