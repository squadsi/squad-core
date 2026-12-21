"""test_code_ratchets.py — the five excellence ratchets (P0.1).

CODE_EXCELLENCE_PLAN.md: install a CI wall for every audited disease
BEFORE the surgery, so the 5.5→9 climb is one-way. Existing debt is
FROZEN in tests/ratchet_baseline.json — only NEW debt fails.

Banking improvements: when you reduce a file's debt, regenerate the
baseline in the same PR (python - <<'PY' ... collect+dump per the
header of ratchet_baseline.json) so the win is locked in. A baseline
entry that no longer matches reality in the LOOSER direction fails the
dead-entry check — the ledger stays honest both ways.

Grandfather exemptions: adding a NEW entry to the baseline requires a
`Ratchet-Exemption:` line in the PR description (reviewed by ops) —
see the plan's B5 rule.
"""
from __future__ import annotations

import json
import pathlib

from observability.code_health import (
    FUNC_CEILING,
    GOD_MODULE_CEILING,
    agent_root,
    collect,
)

_BASELINE = json.loads(
    (pathlib.Path(__file__).parent / "ratchet_baseline.json").read_text()
)


def _metrics():
    if not hasattr(_metrics, "_cache"):
        _metrics._cache = collect(agent_root())
    return _metrics._cache


# ── Ratchet 1: god-module ceiling ────────────────────────────────────────

def test_ratchet_no_new_god_modules():
    """Frozen offenders may not GROW; new files stay ≤ the ceiling."""
    frozen = _BASELINE["file_loc"]
    violations = []
    for path, loc in _metrics()["file_loc"].items():
        if path in frozen:
            if loc > frozen[path]:
                violations.append(
                    f"{path}: {frozen[path]} → {loc} LOC (frozen file grew)")
        elif loc > GOD_MODULE_CEILING:
            violations.append(
                f"{path}: {loc} LOC (new file over the {GOD_MODULE_CEILING} ceiling)")
    assert not violations, (
        "GOD-MODULE RATCHET:\n  " + "\n  ".join(violations)
        + "\n  → split the module, or bank a justified exemption "
        "(Ratchet-Exemption line in the PR + baseline entry)."
    )


# ── Ratchet 1b: god-function ceiling ─────────────────────────────────────

def test_ratchet_no_new_god_functions():
    """The file-LOC ratchet can't see a 4000-line function inside a frozen
    file. This freezes every function already over FUNC_CEILING (they may only
    SHRINK) and blocks any NEW function over the ceiling — so the god-functions
    can be split down but never grow, and no new ones appear."""
    frozen = _BASELINE.get("func_loc", {})
    violations = []
    for key, loc in _metrics()["big_functions"].items():
        if key in frozen:
            if loc > frozen[key]:
                violations.append(
                    f"{key}: {frozen[key]} → {loc} LOC (god-function grew)")
        else:
            violations.append(
                f"{key}: {loc} LOC (new function over the {FUNC_CEILING} ceiling)")
    assert not violations, (
        "GOD-FUNCTION RATCHET:\n  " + "\n  ".join(violations)
        + f"\n  → keep functions ≤ {FUNC_CEILING} LOC (extract helpers), or bank "
        "a justified exemption (Ratchet-Exemption line in the PR + baseline "
        "entry). Frozen god-functions may shrink freely."
    )


# ── Ratchet 2: bare excepts ──────────────────────────────────────────────

def test_ratchet_no_new_bare_excepts():
    frozen = _BASELINE["bare_excepts"]
    violations = []
    for path, n in _metrics()["bare_excepts"].items():
        allowed = frozen.get(path, 0)
        if n > allowed:
            violations.append(f"{path}: {allowed} → {n} bare excepts")
    assert not violations, (
        "BARE-EXCEPT RATCHET:\n  " + "\n  ".join(violations)
        + "\n  → catch a concrete exception (and log it), never `except:`."
    )


# ── Ratchet 3: print budget ──────────────────────────────────────────────

def test_ratchet_print_budget():
    frozen = _BASELINE["prints"]
    violations = []
    for path, n in _metrics()["prints"].items():
        allowed = frozen.get(path, 0)
        if n > allowed:
            violations.append(f"{path}: {allowed} → {n} print() calls")
    assert not violations, (
        "PRINT-BUDGET RATCHET:\n  " + "\n  ".join(violations)
        + "\n  → new logging goes through the structured logger "
        "(observability.logging), not print()."
    )


# ── Ratchet 3b: silent-except budget ─────────────────────────────────────

def test_ratchet_no_new_silent_excepts():
    """A silent handler — `except …: pass|return|continue` that neither logs
    nor re-raises — makes a failure vanish with no trace (2026-07-05 audit: the
    hot path swallowed errors invisibly, the zombie/scattered-failure class).
    Today's swallows are frozen; new code must LOG the error it swallows (or
    re-raise), or bank a justified exemption."""
    frozen = _BASELINE["silent_excepts"]
    violations = []
    for path, n in _metrics()["silent_excepts"].items():
        allowed = frozen.get(path, 0)
        if n > allowed:
            violations.append(f"{path}: {allowed} → {n} silent excepts")
    assert not violations, (
        "SILENT-EXCEPT RATCHET:\n  " + "\n  ".join(violations)
        + "\n  → log the swallowed error (get_logger(...).warning/exception) "
        "or re-raise; a bare best-effort swallow hides the next zombie."
    )


# The reverse check (registry entries no code reads) lives in
# tests/test_flag_registry_schema.py::test_every_flag_has_a_reader — it scans the whole
# repository (browser / builder services, compose files, admin UI), not only services/agent,
# and the registry data moved to flags/registry.json so it no longer counts as its own reader.


# ── Ratchet 5: single state source ───────────────────────────────────────

def test_ratchet_single_state_source():
    """No module outside v2/states.py may define its own collection
    containing the terminal-state sentinels — that drift manufactures
    zombies (six competing lists existed at freeze time; shrink-only)."""
    frozen = _BASELINE["state_list_sites"]
    violations = []
    for path, n in _metrics()["state_list_sites"].items():
        allowed = frozen.get(path, 0)
        if n > allowed:
            violations.append(f"{path}: {allowed} → {n} state-list literals")
    assert not violations, (
        "STATE-SOURCE RATCHET:\n  " + "\n  ".join(violations)
        + "\n  → import from v2/states.py instead of declaring a local list."
    )


# ── Meta: baseline can't drift looser than reality ──────────────────────

def test_baseline_has_no_dead_god_entries():
    """A frozen god-module that shrank below the ceiling (or vanished)
    must leave the baseline — banking the improvement permanently."""
    current = _metrics()["file_loc"]
    stale = [p for p, frozen_loc in _BASELINE["file_loc"].items()
             if current.get(p, 0) <= GOD_MODULE_CEILING]
    assert not stale, (
        "Bank your win: these files dropped below the ceiling — remove "
        "them from ratchet_baseline.json so they can never grow back:\n  "
        + "\n  ".join(stale)
    )
