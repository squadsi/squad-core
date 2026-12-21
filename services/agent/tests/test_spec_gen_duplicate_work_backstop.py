"""test_spec_gen_duplicate_work_backstop — 2026-05-27.

Pins the duplicate-work backstop added after the 2026-05-27 CRM-spec
incident (spec_8bf2ecf81dcd4bde / S-QGQJ9T):
  - Discovery correctly inventoried 8+ Lead Engine components as
    `complete`.
  - Spec_gen ignored the prose "complete → NO todo" rule and emitted
    7 todos that re-built Lead model, Rate, Status, Events, Update
    Lead — all marked complete.
  - User got duplicate work scheduled. Same root cause as the discovery
    runaway: LLM ignored prose-only instructions.

Two test families:
  1. Wiring: source-level checks that the judge method exists, the
     backstop block exists in the spec_gen flow, and the regenerate
     path is reachable. Immune to sys.modules pollution.
  2. Behavior: runtime unit tests of `_judge_duplicate_todos` with a
     stubbed _llm_structured_call — verify it parses verdicts, ignores
     bad data, and returns the expected shape.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.usefixtures("stub_model_resolver")  # no hidden default model in squad-core

ROOT = Path(__file__).resolve().parents[1]
ORCH = ROOT / "v2" / "orchestration" / "spec_orchestrator.py"


def _orch_src() -> str:
    return ORCH.read_text(encoding="utf-8")


# ── Source-level wiring ──────────────────────────────────────────────

def test_judge_duplicate_todos_method_exists():
    """Method must exist on the orchestrator — the backstop's brain."""
    src = _orch_src()
    assert "def _judge_duplicate_todos(" in src, (
        "_judge_duplicate_todos missing — duplicate-work backstop "
        "has no judge to call"
    )


def test_judge_uses_validation_task_type():
    """The judge uses the cheap `validation` stage_model_config — not
    spec_generation (which would be expensive and recursive)."""
    src = _orch_src()
    # Anchor on the judge method body (between def line and the next
    # method def).
    _start = src.find("def _judge_duplicate_todos(")
    assert _start != -1
    _end = src.find("\n    def ", _start + 1)
    _body = src[_start:_end if _end > 0 else len(src)]
    assert 'task_type="validation"' in _body, (
        "judge doesn't use task_type='validation' — wrong cost stage / "
        "could recurse into spec_generation"
    )


def test_judge_fails_soft_on_llm_error():
    """If the judge LLM call fails or returns unparseable JSON, the
    method must return [] — never block spec_gen on a validation outage.
    Verified by checking the early-return-on-failure branches exist."""
    src = _orch_src()
    _start = src.find("def _judge_duplicate_todos(")
    _end = src.find("\n    def ", _start + 1)
    _body = src[_start:_end if _end > 0 else len(src)]
    # The two soft-fail paths: LLM raised + LLM returned ok=False.
    assert "spec_gen.duplicate_judge_call_failed" in _body, (
        "no log line for judge-call exception — failure is invisible"
    )
    assert "spec_gen.duplicate_judge_unparseable" in _body, (
        "no log line for unparseable judge response"
    )
    # Both error paths must return [] (fail-soft).
    assert _body.count("return []") >= 3, (
        f"judge has fewer than 3 `return []` early-exits "
        f"(got {_body.count('return []')}) — fail-soft path may be missing"
    )


def test_backstop_block_exists_in_spec_gen_flow():
    """The backstop block runs AFTER inventory-contradiction (which
    handles 0-todos-with-gaps) and BEFORE routing-contradiction (which
    handles wrong project_ids). Order matters: a regenerate here may
    fix routing too, so we want this to run first."""
    src = _orch_src()
    _inv = src.find("Inventory-contradiction backstop (2026-05-21)")
    _dup = src.find("Duplicate-work backstop (2026-05-27)")
    _route = src.find("Routing-contradiction backstop (2026-05-21)")
    assert _inv != -1, "Inventory-contradiction backstop banner missing"
    assert _dup != -1, "Duplicate-work backstop banner missing"
    assert _route != -1, "Routing-contradiction backstop banner missing"
    assert _inv < _dup < _route, (
        f"backstop order wrong: inventory={_inv}, duplicate={_dup}, "
        f"routing={_route} — duplicate must sit between the other two"
    )


def test_backstop_only_runs_when_components_and_todos_exist():
    """No-op fast path: if there are no complete components OR no
    todos, the judge isn't called. Avoids wasting an LLM call on
    empty inputs and guarantees the regenerate doesn't fire on empty
    todos (which would conflict with the inventory-contradiction
    backstop above)."""
    src = _orch_src()
    # The guarded condition.
    assert re.search(
        r"if _complete_components and _current_todos and result\.get\(\"ok\"\):",
        src,
    ), "backstop guard missing or differs — judge may run on empty inputs"


def test_backstop_forces_regenerate_with_offending_pairs():
    """The regenerate prompt must NAME the offending todo↔component
    pairs (not just say 'fix this'). Otherwise the LLM has no signal
    about WHAT specifically was wrong."""
    src = _orch_src()
    assert "DUPLICATE WORK" in src
    # Must format the dupe pairs into the regen message.
    assert "re-creates COMPLETE component:" in src, (
        "regen prompt doesn't name the offending component — LLM has "
        "no signal what to drop"
    )
    assert "_d['todo_description_head']" in src


def test_backstop_emits_recovery_log_on_success():
    """On a successful regenerate, log a clear recovery event so ops
    can see the backstop fired AND succeeded (vs fired-but-didn't-help)."""
    src = _orch_src()
    assert "spec_gen.duplicate_work_recovered" in src
    assert "spec_gen.duplicate_work_detected" in src
    assert "spec_gen.regenerate_failed_dupe" in src


# ── Deterministic second pass (2026-05-27) ───────────────────────────

def test_deterministic_drop_runs_after_regenerate():
    """The deterministic-drop block must sit AFTER the regenerate
    try/except — the whole point is to catch dupes that the regen
    failed to remove. If it ran before, it would drop the LLM's
    candidate fix before the regen got a chance."""
    src = _orch_src()
    idx_regen = src.find("spec_gen.regenerate_failed_dupe")
    idx_drop = src.find("spec_gen.duplicate_work_deterministic_drop")
    assert idx_regen != -1, "regen failure log missing"
    assert idx_drop != -1, "deterministic drop log missing"
    assert idx_regen < idx_drop, (
        "deterministic drop runs BEFORE the regenerate — it would "
        "delete todos the regen was supposed to fix"
    )


def test_deterministic_drop_is_inside_if_dupes_block():
    """Only run the second-pass judge AFTER the first pass found
    duplicates. Otherwise every clean spec pays for an extra LLM
    call, and two independent judge runs on a CLEAN spec might
    disagree and drop legitimate todos. Anchor: the
    `deterministic_drop` log line must appear after the
    `duplicate_work_recovered` line (which is inside if _dupes)
    AND before the routing-contradiction block (which is at the
    outer level)."""
    src = _orch_src()
    idx_recovered = src.find("spec_gen.duplicate_work_recovered")
    idx_drop = src.find("spec_gen.duplicate_work_deterministic_drop")
    idx_routing = src.find("Routing-contradiction backstop (2026-05-21)")
    assert idx_recovered < idx_drop < idx_routing, (
        "deterministic drop is not properly nested inside if _dupes — "
        "it would run on clean specs and waste an LLM call"
    )


def test_deterministic_drop_writes_through_both_dicts():
    """`parsed` and `result['parsed']` should be the same reference,
    but write through both defensively so a future refactor that
    diverges them doesn't silently let dupes through. Pin both writes."""
    src = _orch_src()
    # Re-pinned 2026-09-06 (audit/refutations): the drop goes through
    # `rebind.compact_todos`, which trims the todo list AND remaps every
    # contract party + dag[] edge (the bare `parsed["todos"] = _kept` write
    # left stale todo_idx parties → finalize GREEN on a ghost route).
    assert "compact_todos(parsed, _drop_idx)" in src, (
        "deterministic drop doesn't compact `parsed` through rebind.compact_todos — "
        "the trimmed list never reaches persistence / contracts keep stale indices"
    )
    # result["parsed"] (defensive mirror when the references diverge)
    assert 'compact_todos(result["parsed"], _drop_idx)' in src, (
        "deterministic drop doesn't mirror to result[\"parsed\"] — "
        "if those references diverge, the trimmed list is lost"
    )


def test_deterministic_drop_uses_set_for_drop_indices():
    """Building drop_idx as a set means the inner loop is O(N) instead
    of O(N*K). Cheap correctness check — also makes the loop
    deterministic regardless of judge output ordering."""
    src = _orch_src()
    # Re-pinned 2026-09-06 (audit/refutations): the set is built the same way,
    # then a contract PRODUCER whose consumer survives is vetoed (never dropped).
    assert "vetoed_drop_idxs(parsed.get(\"contracts\"), {d[\"todo_idx\"] for d in _post_dupes})" in src


# ── Runtime behavior of _judge_duplicate_todos ────────────────────────

def _make_orchestrator():
    """Build a minimal orchestrator instance without running its
    constructor (which needs DB/wa_send_func). _judge_duplicate_todos
    only needs `self`; we don't touch any other attribute."""
    from v2.orchestration.spec_orchestrator import SpecOrchestrator
    return SpecOrchestrator.__new__(SpecOrchestrator)


def test_judge_returns_empty_when_inputs_are_empty():
    orch = _make_orchestrator()
    assert orch._judge_duplicate_todos(todos=[], complete_components=[]) == []
    assert orch._judge_duplicate_todos(
        todos=[{"description": "x"}], complete_components=[],
    ) == []
    assert orch._judge_duplicate_todos(
        todos=[], complete_components=[{"component": "X", "status": "complete"}],
    ) == []


def test_judge_parses_verdicts_into_dupe_list(monkeypatch):
    """Given a stubbed LLM returning two verdicts (one duplicate, one
    null), the judge must return ONLY the duplicate, with correct
    indices and component name."""
    import v2.brain as _brain

    def _stub_call(*, system_prompt, user_prompt, task_type, max_tokens):  # noqa: ARG001
        return {
            "ok": True,
            "parsed": {
                "verdicts": [
                    {"todo_idx": 0, "duplicates": 1, "evidence": "re-creates Lead model"},
                    {"todo_idx": 1, "duplicates": None, "evidence": "addresses missing Opt-In wiring"},
                ],
            },
            "raw": "", "error": "", "model": "stub", "provider": "stub",
            "task_type": "validation",
            "in_tokens": 0, "out_tokens": 0, "latency_ms": 0,
        }

    monkeypatch.setattr(_brain, "_llm_structured_call", _stub_call)

    orch = _make_orchestrator()
    todos = [
        {"description": "Create Lead model with EF Core fields..."},
        {"description": "Wire Opt-In submission to create/update Lead..."},
    ]
    components = [
        {"component": "Lead Data Storage", "status": "complete", "notes": "ACA_FUN_Lead model"},
    ]
    out = orch._judge_duplicate_todos(todos=todos, complete_components=components)
    assert len(out) == 1
    assert out[0]["todo_idx"] == 0
    assert out[0]["duplicates_component"] == "Lead Data Storage"
    assert "Lead model" in out[0]["todo_description_head"]


def test_judge_ignores_bad_verdict_shapes(monkeypatch):
    """The judge must tolerate junk verdicts (missing fields, out-of-range
    component numbers, non-int indices) without raising."""
    import v2.brain as _brain

    def _stub_call(**_kw):
        return {
            "ok": True,
            "parsed": {
                "verdicts": [
                    {"todo_idx": "not_an_int", "duplicates": 1},  # bad idx
                    {"todo_idx": 0, "duplicates": 999},            # OOR component
                    {"todo_idx": 0, "duplicates": None},           # null = not a dupe
                    "not_a_dict",                                  # garbage
                    {"todo_idx": 0, "duplicates": 1},              # valid — should land
                ],
            },
            "raw": "", "error": "", "model": "stub", "provider": "stub",
            "task_type": "validation",
            "in_tokens": 0, "out_tokens": 0, "latency_ms": 0,
        }

    monkeypatch.setattr(_brain, "_llm_structured_call", _stub_call)

    orch = _make_orchestrator()
    todos = [{"description": "do thing"}]
    components = [{"component": "Thing", "status": "complete", "notes": ""}]
    out = orch._judge_duplicate_todos(todos=todos, complete_components=components)
    assert len(out) == 1
    assert out[0]["todo_idx"] == 0
    assert out[0]["duplicates_component"] == "Thing"


def test_judge_returns_empty_when_llm_not_ok(monkeypatch):
    """When the LLM call returns ok=False, the judge MUST return []
    (fail-soft) — never propagate a phantom verdict that would trigger
    an unwarranted regenerate."""
    import v2.brain as _brain

    def _stub_call(**_kw):
        return {
            "ok": False, "parsed": {}, "raw": "garbage",
            "error": "parse failed", "model": "stub", "provider": "stub",
            "task_type": "validation",
            "in_tokens": 0, "out_tokens": 0, "latency_ms": 0,
        }

    monkeypatch.setattr(_brain, "_llm_structured_call", _stub_call)

    orch = _make_orchestrator()
    out = orch._judge_duplicate_todos(
        todos=[{"description": "x"}],
        complete_components=[{"component": "X", "status": "complete"}],
    )
    assert out == []


def test_judge_returns_empty_when_llm_raises(monkeypatch):
    """LLM call raising → judge returns [] (fail-soft, logs warning)."""
    import v2.brain as _brain

    def _stub_call(**_kw):
        raise RuntimeError("network blip")

    monkeypatch.setattr(_brain, "_llm_structured_call", _stub_call)

    orch = _make_orchestrator()
    out = orch._judge_duplicate_todos(
        todos=[{"description": "x"}],
        complete_components=[{"component": "X", "status": "complete"}],
    )
    assert out == []
