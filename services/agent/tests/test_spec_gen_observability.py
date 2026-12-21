"""test_spec_gen_observability — 2026-05-27.

Pins the breadcrumb log lines added to spec_generator + spec_orchestrator
after session a788f9af went silent for 17 minutes between
`progress_heartbeat.started` and the user-initiated cancel.

Pre-fix, there were ZERO log lines from STAGE: SPEC_GENERATION onward
until the cost-table row landed (and on the hang, no row landed either).
Now every step inside generate_spec emits a breadcrumb, and the
orchestrator runs a 30s watchdog that prints `spec_gen.in_flight`
beats while the worker thread is alive.

Source-level tests — read the files as text. Immune to sys.modules
pollution and don't depend on running the actual code path.

Critical invariants pinned here:
  1. start / model_resolved / atlas_enrich_start / atlas_enrich_done
     / prompt_built / llm_call_start / llm_call_done / llm_call_failed
     breadcrumbs exist in spec_generator.generate_spec.
  2. The orchestrator wraps `asyncio.to_thread(generate_spec, ...)` in
     a watchdog task that's cancelled in the existing finally block.
  3. The watchdog logs `spec_gen.in_flight` and uses asyncio.sleep(30).
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC_GEN = ROOT / "v2" / "agents" / "spec_generator.py"
ORCH = ROOT / "v2" / "orchestration" / "spec_orchestrator.py"


def _spec_gen_src() -> str:
    return SPEC_GEN.read_text(encoding="utf-8")


def _orch_src() -> str:
    return ORCH.read_text(encoding="utf-8")


# ── spec_generator.generate_spec breadcrumbs ─────────────────────────

def test_spec_gen_start_breadcrumb_exists():
    """First line after generate_spec entry must log a start
    breadcrumb so we know when the function ran."""
    src = _spec_gen_src()
    assert "[spec_gen] start sid=" in src, (
        "missing [spec_gen] start breadcrumb in generate_spec — next "
        "hang gives no signal that the function ran at all"
    )


def test_spec_gen_model_resolved_breadcrumb_exists():
    """After _get_litellm_model resolves, emit which model + max_tokens."""
    src = _spec_gen_src()
    assert "[spec_gen] model_resolved sid=" in src


def test_spec_gen_atlas_enrich_breadcrumbs_exist():
    """Atlas enrichment (DB calls) is one of three likely hang points
    (LLM call, atlas calls, model resolve). Need start/done pair so we
    can see if atlas took N seconds vs hung forever."""
    src = _spec_gen_src()
    assert "[spec_gen] atlas_enrich_start sid=" in src
    assert "[spec_gen] atlas_enrich_done sid=" in src
    # Failure path also logs, doesn't swallow silently.
    assert "[spec_gen] atlas_enrich_failed sid=" in src


def test_spec_gen_prompt_built_breadcrumb_exists():
    """After _build_user_prompt, log prompt_chars + elapsed. Big
    prompts may also be slow to build (vibe file load, etc.)."""
    src = _spec_gen_src()
    assert "[spec_gen] prompt_built sid=" in src
    assert "prompt_chars=" in src


def test_spec_gen_llm_call_start_breadcrumb_exists():
    """The most likely hang point. Emit BEFORE the litellm call so a
    silent hang shows `llm_call_start` with no `llm_call_done` after."""
    src = _spec_gen_src()
    assert "[spec_gen] llm_call_start sid=" in src


def test_spec_gen_llm_call_done_breadcrumb_exists():
    """After litellm returns, log ok/in_tokens/out_tokens/elapsed."""
    src = _spec_gen_src()
    assert "[spec_gen] llm_call_done sid=" in src
    # Must surface success + token counts so the no-cost-row case is
    # diagnosable without joining DB tables.
    assert "ok=" in src
    assert "in_tokens=" in src
    assert "out_tokens=" in src


def test_spec_gen_llm_call_wraps_in_baseexcept():
    """The litellm call must be wrapped in `try: ... except BaseException`
    so a cancel/exception mid-call emits llm_call_failed instead of
    leaving zero trace (the original silent-hang failure mode).

    BaseException — not Exception — because asyncio.CancelledError
    derives from BaseException in Python 3.8+. An outer cancel during
    the LLM call must STILL leave a log line before re-raising."""
    src = _spec_gen_src()
    assert "except BaseException as _llm_err:" in src, (
        "litellm call not wrapped in BaseException — silent cancel "
        "during call leaves no log trace"
    )
    assert "[spec_gen] llm_call_failed sid=" in src
    # And it MUST re-raise — never swallow. Cancellation must propagate
    # so the outer dispatch handler sees it. Anchor on the UNIQUE log
    # line (the bare "llm_call_failed" substring also appears in an
    # unrelated function's return-string at ~line 2816).
    _after = src.split('"[spec_gen] llm_call_failed sid=')[1][:600]
    assert "\n        raise\n" in _after, (
        "llm_call_failed path does not re-raise — would swallow cancel"
    )


# ── Orchestrator watchdog ────────────────────────────────────────────

def test_orchestrator_watchdog_is_defined():
    """The 30s in-flight watchdog must exist and use asyncio.sleep(30)."""
    src = _orch_src()
    assert "async def _spec_gen_watchdog" in src, (
        "watchdog coroutine missing — silent hangs will have no "
        "periodic server-side log signal"
    )
    assert "await asyncio.sleep(30)" in src, (
        "watchdog doesn't sleep 30s between beats"
    )
    assert '"spec_gen.in_flight"' in src, (
        "watchdog doesn't emit spec_gen.in_flight event"
    )


def test_orchestrator_watchdog_is_started_before_to_thread():
    """The watchdog must be created as a task BEFORE the asyncio.to_thread
    call — otherwise it can't beat during the hang."""
    src = _orch_src()
    # The order: _watchdog = asyncio.create_task(...) appears before
    # `result = await asyncio.to_thread(\n                generate_spec`.
    idx_watchdog = src.find("_watchdog = asyncio.create_task(")
    idx_thread = src.find(
        "result = await asyncio.to_thread(\n                generate_spec"
    )
    assert idx_watchdog != -1, "watchdog task creation not found"
    assert idx_thread != -1, "asyncio.to_thread(generate_spec, ...) not found"
    assert idx_watchdog < idx_thread, (
        "watchdog started AFTER to_thread — beats won't fire during "
        "the hang they're meant to detect"
    )


def test_orchestrator_watchdog_is_cancelled_in_finally():
    """The watchdog must be cancelled in the existing finally block
    so it doesn't leak after generate_spec completes/fails. The
    existing _hb_task.cancel() block is the right anchor."""
    src = _orch_src()
    # Both cancels must live inside the same finally block. Cheap proxy:
    # _hb_task.cancel() and _watchdog.cancel() within 25 lines of each
    # other, in source order.
    idx_hb = src.find("_hb_task.cancel()")
    idx_wd = src.find("_watchdog.cancel()")
    assert idx_hb != -1, "_hb_task.cancel() anchor missing"
    assert idx_wd != -1, "_watchdog.cancel() missing — watchdog leaks"
    # Watchdog cancel must come AFTER _hb_task cancel (we appended it).
    assert idx_wd > idx_hb
    # And within 600 chars — i.e. same finally block.
    assert idx_wd - idx_hb < 600, (
        "_watchdog.cancel() too far from _hb_task.cancel() — likely "
        "not in the same finally block"
    )
