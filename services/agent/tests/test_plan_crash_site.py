"""Red→green for the planner crash-site locator (SISA 2026-10-03).

Root (spec_a92978d9b3eb4a19): a planning crash persisted a BARE
`AttributeError: 'NoneType' object has no attribute 'get'` with no location;
`_plan_milestone`'s top-level `except` only `print_exc()`'d the traceback to
CloudWatch, which purges within days — so the crashing `.get` line was lost and
the fix became un-localizable across a ~2,900-line function.

The fix adds `v2.agents.planning.plan_crash_site.crash_site_suffix`, appended to
the persisted crash string so the milestone row itself records WHERE planning
crashed. These tests pin:
  1. the locator points at the DEEPEST frame (the real crash site),
  2. it is fail-open (None / no-traceback → ""),
  3. it is classification-SAFE: appending it can never introduce a multi-word
     `_classify_failure_cause` pattern (no Goodhart on the metric SISA is scored
     on), and
  4. the spec_pipeline crash handler actually WIRES it into both the `_ms_fail`
     call and the returned `error` (source assertion — red before the fix).
"""
from __future__ import annotations

import os
import re

from v2.agents.planning.plan_crash_site import crash_site_suffix


def _boom_get():
    # A faithful reproduction of the observed crash shape: `.get` on None.
    none_value = None
    return none_value.get("x")  # intentional AttributeError


def test_locator_points_at_deepest_frame():
    try:
        _boom_get()
    except Exception as e:  # noqa: BLE001
        suffix = crash_site_suffix(e)
    assert suffix, "expected a non-empty crash-site suffix for a real exception"
    # Deepest frame is the helper that actually did `.get` on None.
    assert "plan_crash_site" in suffix or "test_plan_crash_site" in suffix
    assert "in _boom_get" in suffix
    assert re.match(r"^ @ \S+:\d+ in \S+$", suffix), (
        f"suffix must be a single ` @ file:line in func` token group, got {suffix!r}"
    )


def test_fail_open_on_no_traceback():
    # An exception that was never raised has no __traceback__.
    assert crash_site_suffix(ValueError("never raised")) == ""
    assert crash_site_suffix(None) == ""


def test_classification_safe_no_multiword_pattern_injected():
    """The suffix must not contain any multi-word failure-cause pattern — those
    all carry a space, and a `file:line in func` locator's tokens are
    space-free identifiers, so appending it can never flip `failure_cause`."""
    # Representative multi-word patterns from _classify_failure_cause.
    multiword = [
        "planner blocked", "analysis blocked", "no heartbeat in",
        "sweep marked failed", "exit status 1", "machine_plan has no",
        "all repos for project", "failed to clone", "preamble loop",
        "does not match the codebase", "chain exhausted",
    ]

    # Build a locator from an adversarially-named frame; identifiers cannot
    # contain spaces, so no multi-word phrase can appear regardless.
    def heartbeat_blocked_analysis_func():
        none_value = None
        return none_value.get("x")

    try:
        heartbeat_blocked_analysis_func()
    except Exception as e:  # noqa: BLE001
        suffix = crash_site_suffix(e)

    for pat in multiword:
        assert pat not in suffix, (
            f"locator must never contain the classifier pattern {pat!r}: {suffix!r}"
        )


def test_crash_handler_wires_the_locator():
    """spec_pipeline's top-level planner except must append the locator to BOTH
    the _ms_fail error and the returned error dict (red before the fix)."""
    here = os.path.dirname(__file__)
    src_path = os.path.join(
        here, "..", "v2", "orchestration", "spec_pipeline.py"
    )
    with open(src_path, encoding="utf-8") as fh:
        src = fh.read()
    assert "from v2.agents.planning.plan_crash_site import crash_site_suffix" in src
    assert "_site = crash_site_suffix(e)" in src
    # Both persisted strings carry the suffix.
    assert 'str(e)[:200]}{_site}"' in src, "_ms_fail error must append {_site}"
    assert 'str(e)[:300]}{_site}"' in src, "returned error must append {_site}"
