"""Refuse a FUZZY "no changes needed" when discovery ALREADY localized a real gap.

The empty-plan classifier in `_plan_milestone` has a defense-in-depth escape
hatch: when the planner emits a machine_plan with all-empty file buckets, a broad
substring match (`_plan_declares_no_changes` — "already present", "already in
place", Arabic "بالفعل" …) reclassifies it as a clean `no_diff` no-op instead of
hard-failing. That is correct when the requested state genuinely already holds.

But it is the BLINDED-PLANNER signature when discovery already pinned a concrete
gap to fix. Live failure (2026-09-16): the customer's "Tamara payment fails for
the National-Day offer" bug was RE-SENT 4× in a day — discovery root-caused it
correctly every time (currency mismatch localized to the backend), yet the
planner emitted an EMPTY plan whose prose said the handling was "already present";
the fuzzy match completed the spec clean ("already in place"); zero code changed;
the customer re-sent. Each was a NEW session, so nothing learned it was a repeat.

This module is the discriminator: when discovery localized a real gap, an empty
plan that merely NARRATES no-change is untrustworthy and must NOT be accepted as
a fuzzy no-op — it should be re-planned (forced PLAN_REPAIR) or fail HONESTLY.
A DELIBERATE `NO_CHANGES_NEEDED:` first-line marker (authoritative) is still
honored; only the fuzzy prose arm is refused on a gap.

Pure + defensive: any shape problem → False, so a spec where discovery found
NOTHING to fix keeps the exact prior behavior (a genuine no-op still completes).
"""
from __future__ import annotations

from observability.logging import get_logger

_log = get_logger("squadcode.no_diff_gap_guard")

# Component-inventory statuses that mean "there is still work to do" — a gap to
# close. Anything else (notably "complete") is treated as already-built. Mirrors
# the vocab in v2/agents/planning/reuse_existing.py + empty_plan_corrective.py.
_GAP_STATUSES = frozenset({"missing", "absent", "partial", "incomplete", "broken"})


def per_step_on() -> bool:
    try:
        return True
    except Exception as e:  # noqa: BLE001 — flag store down → env / default on
        _log.debug("gap_guard_flag_failed", error=type(e).__name__)
        return True


def _field(t: dict, key: str):
    d = t.get("data") if isinstance(t.get("data"), dict) else {}
    return t.get(key) if t.get(key) is not None else d.get(key)


def _covers(t: dict) -> list:
    c = _field(t, "covers")
    return [str(x) for x in c if isinstance(x, str) and x] if isinstance(c, list) else []


def closed_by_earlier_steps(todo: dict, spec_todos: list) -> set:
    """PURE. Inventory ids covered by a COMPLETED step that comes before `todo`."""
    tid = str(todo.get("id") or "")
    ids = [str(t.get("id") or "") for t in spec_todos or [] if isinstance(t, dict)]
    pos = ids.index(tid) if tid in ids else len(ids)
    closed: set = set()
    for t in (spec_todos or [])[:pos]:
        if isinstance(t, dict) and str(t.get("state") or t.get("status") or "").lower() in ("completed", "complete", "done"):
            closed |= set(_covers(t))
    return closed


def step_gap_ids(session_data, todo: dict, spec_todos: list) -> set:
    """PURE. The gap inventory ids mapped to THIS step and not already closed by an
    earlier completed step."""
    mine = set(_covers(todo))
    inv = (session_data or {}).get("discovery_component_inventory") if isinstance(session_data, dict) else None
    gaps = {str(c.get("id")) for c in inv or [] if isinstance(c, dict) and c.get("id")
            and str(c.get("status") or "").strip().lower() in _GAP_STATUSES}
    return (gaps & mine) - closed_by_earlier_steps(todo, spec_todos)


def _spec_todos(todo: dict) -> list:
    spec_id = str(todo.get("spec_id") or "")
    if not spec_id:
        return []
    try:
        from v2.spec import list_todos_for_spec  # noqa: PLC0415
        return list_todos_for_spec(spec_id) or []
    except Exception as e:  # noqa: BLE001 — no spec view → nothing closed earlier
        _log.debug("gap_guard_spec_todos_failed", error=type(e).__name__)
        return []


def discovery_localized_a_gap(session_data, todo=None, spec_todos=None) -> bool:
    """Spec-wide gap (below) — or, with `todo` and gap-guard-per-step on, only
    the gaps mapped to THIS step (its `covers`) that no earlier completed step
    closed. S-BXS7JH.M2 (2026-11-12): a verify step was refused because inventory
    items its predecessor had already closed still read «partial» spec-wide. A
    step without `covers` keeps the spec-wide rule."""
    if isinstance(todo, dict) and _covers(todo) and per_step_on() and isinstance(session_data, dict):
        rc = session_data.get("discovery_root_cause")
        if isinstance(rc, dict) and (str(rc.get("file") or "").strip() or str(rc.get("symbol") or "").strip()):
            return True
        return bool(step_gap_ids(session_data, todo, spec_todos if spec_todos is not None else _spec_todos(todo)))
    return _spec_wide_gap(session_data)


def _spec_wide_gap(session_data) -> bool:
    """True when discovery pinned a concrete gap to fix:

      * a root cause with a real ``file`` or ``symbol`` target
        (``session_data['discovery_root_cause']``), OR
      * any component the inventory marks missing/partial/broken/incomplete
        (``session_data['discovery_component_inventory'][*]['status']``).

    In that case an EMPTY plan that only narrates "already present" must not be
    accepted as a clean no-op (see module docstring). Pure; ``False`` on any
    non-dict / missing / malformed input so the caller keeps prior behavior.
    """
    if not isinstance(session_data, dict):
        return False

    rc = session_data.get("discovery_root_cause")
    if isinstance(rc, dict) and (
        str(rc.get("file") or "").strip() or str(rc.get("symbol") or "").strip()
    ):
        return True

    inv = session_data.get("discovery_component_inventory")
    if isinstance(inv, list):
        for comp in inv:
            if isinstance(comp, dict) and (
                str(comp.get("status") or "").strip().lower() in _GAP_STATUSES
            ):
                return True

    return False


# A bug spec at/above this confidence is trusted as "the customer reports
# something BROKEN" for the purpose of refusing a fuzzy no-op. Set BELOW the
# root-cause localization floor (0.6, diagnosis/__init__.py) on purpose: the whole
# point is to catch bugs that ARE classified as bugs but were NOT confidently
# localized — those never populate discovery_root_cause, so discovery_localized_a_gap
# misses them and the fuzzy "already present" arm false-completes them (the Tamara
# re-send class). Near-zero-confidence classifications are excluded as noise.
_BUG_INTENT_CONF_FLOOR = 0.4


def discovery_is_bug_intent(session_data) -> bool:
    """True when discovery classified the request as a BUG (``scope_class == 'bug'``)
    at/above a modest confidence floor. On a bug spec the customer is reporting
    something broken, so an EMPTY plan that merely NARRATES "already present" (the
    FUZZY arm, no deliberate ``NO_CHANGES_NEEDED:`` marker) is almost always the
    blinded-planner rationalizing — refuse it even when discovery could not localize
    a concrete gap. A genuine no-op still completes via the authoritative first-line
    marker, so this only tightens the untrustworthy fuzzy path. Pure; ``False`` on
    any non-dict / missing / malformed input."""
    if not isinstance(session_data, dict):
        return False
    if str(session_data.get("discovery_scope_class") or "").strip().lower() != "bug":
        return False
    raw = session_data.get("discovery_scope_confidence")
    conf = float(raw) if isinstance(raw, (int, float)) else 0.0
    return conf >= _BUG_INTENT_CONF_FLOOR
