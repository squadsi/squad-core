"""Tests for the flag-state audit (A+++ Pillar 1, Step 0).

Pins two invariants:
  1. The report builder tells "live vs dark" truthfully from feature_flags
     rows — including tenant overrides, since-when, unparseable values
     (which must fall back to the code default, mirroring flags.service.is_on).
  2. COST_LEVERS cannot drift into fiction: every key in the table must be
     read via `is_on("<key>"` somewhere in the production source tree, and
     every entry's code_default must be False (the ship-dark law) — pinned as
     invariants, not line numbers.

Runnable:
  - pytest services/agent/tests/test_admin_flag_state.py
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from api.admin_flag_state import (  # noqa: E402
    COST_LEVERS,
    _parse_bool,
    build_flag_state_report,
)

_T1 = datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc)
_T2 = datetime(2026, 7, 10, 12, 0, tzinfo=timezone.utc)


def _row(key, value, scope="global", scope_id="", updated_at=_T1, expires_at=None):
    return {
        "key": key, "value": value, "scope": scope, "scope_id": scope_id,
        "updated_at": updated_at, "expires_at": expires_at,
    }


def _lever(report, key):
    return next(l for l in report["levers"] if l["flag"] == key)


# ── report builder ───────────────────────────────────────────────────────


def test_no_rows_means_every_lever_dark_at_code_default():
    report = build_flag_state_report([], {})
    assert report["summary"]["levers_dark"] == report["summary"]["levers_total"]
    assert report["summary"]["levers_live"] == 0
    for lever in report["levers"]:
        assert lever["live_anywhere"] is False
        assert lever["explicitly_set"] is False
        assert lever["differs_from_code_default"] is False
        assert lever["live_since"] is None


def test_global_on_row_reports_live_with_since():
    report = build_flag_state_report(
        [_row("discovery_compaction", "true", updated_at=_T1)], {}
    )
    lever = _lever(report, "discovery_compaction")
    assert lever["live_anywhere"] is True
    assert lever["effective_global"] is True
    assert lever["differs_from_code_default"] is True
    assert lever["live_since"] == _T1.isoformat()
    assert report["summary"]["levers_live"] == 1


def test_tenant_override_counts_as_live_anywhere_and_resolves_name():
    report = build_flag_state_report(
        [_row("merge_analysis_planning_multiproject", "on", scope="tenant",
              scope_id="t-acme", updated_at=_T2)],
        {"t-acme": "Acme"},
    )
    lever = _lever(report, "merge_analysis_planning_multiproject")
    assert lever["effective_global"] is False          # global untouched
    assert lever["live_anywhere"] is True              # but a tenant runs it
    assert lever["overrides"][0]["tenant_name"] == "Acme"
    assert lever["live_since"] == _T2.isoformat()
    assert report["summary"]["lever_scoped_overrides"] == 1


def test_explicit_false_row_is_dark_but_explicitly_set():
    report = build_flag_state_report([_row("discovery_compaction", "false")], {})
    lever = _lever(report, "discovery_compaction")
    assert lever["explicitly_set"] is True
    assert lever["live_anywhere"] is False
    assert lever["differs_from_code_default"] is False


def test_unparseable_value_falls_back_to_code_default_and_is_flagged():
    report = build_flag_state_report([_row("discovery_compaction", "bananas")], {})
    lever = _lever(report, "discovery_compaction")
    assert lever["effective_global"] is False   # mirrors is_on fallback
    assert lever["live_anywhere"] is False
    assert lever["unparseable"] is True


def test_non_lever_flags_land_in_other_flags_not_levers():
    # executor_compaction locked in 2026-07-18 → it is a plain flag now,
    # not a dark lever; its rows must land in other_flags.
    report = build_flag_state_report(
        [_row("executor_compaction_trigger", "80000"),
         _row("executor_compaction", "true"),
         _row("convergence_measure", "on")],
        {},
    )
    others = {f["flag"] for f in report["other_flags"]}
    assert {"executor_compaction_trigger", "executor_compaction",
            "convergence_measure"} <= others
    assert report["summary"]["rows_total"] == 3
    assert report["summary"]["levers_live"] == 0


def test_earliest_truthy_row_wins_live_since():
    report = build_flag_state_report(
        [_row("discovery_compaction", "true", updated_at=_T2),
         _row("discovery_compaction", "yes", scope="tenant",
              scope_id="t1", updated_at=_T1)],
        {},
    )
    assert _lever(report, "discovery_compaction")["live_since"] == _T1.isoformat()


# ── _parse_bool parity with flags.service.is_on truthiness ───────────────


def test_parse_bool_mirrors_is_on_token_sets():
    for raw in ("true", "1", "yes", "on", " TRUE "):
        assert _parse_bool(raw) is True
    for raw in ("false", "0", "no", "off", " OFF "):
        assert _parse_bool(raw) is False
    for raw in ("bananas", "", "enabled?"):
        assert _parse_bool(raw) is None      # → caller's code default
    assert _parse_bool(None) is None


# ── COST_LEVERS cannot drift from the code ───────────────────────────────


def _source_of_production_tree() -> str:
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    chunks = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            d for d in dirnames
            if d not in (".venv", "tests", "__pycache__", "node_modules")
        ]
        for fn in filenames:
            # The audit module itself must not satisfy its own invariant.
            if fn.endswith(".py") and fn != "admin_flag_state.py":
                try:
                    with open(os.path.join(dirpath, fn), encoding="utf-8") as f:
                        chunks.append(f.read())
                except OSError:
                    pass
    return "\n".join(chunks)


def test_every_lever_key_is_read_in_production_source():
    import re
    src = _source_of_production_tree()
    for key in COST_LEVERS:
        # Matches direct AND aliased reads across line breaks:
        #   is_on("lean_executor", ...) · _is_on_cmp(\n  "discovery_compaction", ...)
        pattern = re.compile(r"is_on\w*\s*\(\s*['\"]" + re.escape(key) + r"['\"]")
        assert pattern.search(src), (
            f"COST_LEVERS entry '{key}' has no is_on() read site — "
            "the audit table drifted from the code; fix the table."
        )


def test_every_lever_ships_dark_by_code_default():
    for key, meta in COST_LEVERS.items():
        assert meta["code_default"] is False, (
            f"'{key}' claims a truthy code default — the ship-dark law says "
            "cost levers default OFF in code; if this changed on purpose, a "
            "lock-in PR should REMOVE the lever from the audit table instead."
        )
