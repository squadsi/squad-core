"""Architecture barrier (Priority #2): the API edge must not import the Core.

Rides the existing pytest CI so the boundary is guarded on every run — no new
tool or CI step. The rule + frozen baseline live in
``scripts/check_api_core_boundary.py``; see that module for the why.
"""
from __future__ import annotations

import importlib.util
import os

_GUARD = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "scripts", "check_api_core_boundary.py",
)
_spec = importlib.util.spec_from_file_location("_api_core_boundary", _GUARD)
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)


def test_no_new_api_to_core_imports():
    """No edge file may import the Core beyond the frozen baseline.

    A failure here means an API-edge module (main / api / routers) gained a new
    direct import of the Core (claude_runner / v2.orchestration / v2.agents /
    atlas). Route the work through the ARQ seam (job_queue.enqueue_*) instead.
    """
    new = sorted(guard.find_edges() - guard.BASELINE)
    assert not new, (
        "New API→Core import(s) — route via job_queue.enqueue_* instead:\n  "
        + "\n  ".join(new)
    )


def test_baseline_has_no_stale_entries():
    """Every baseline entry must still describe a real edge — once a decoupling
    PR removes the import, its baseline line must be deleted too, so the list
    keeps shrinking honestly toward empty."""
    stale = sorted(guard.BASELINE - guard.find_edges())
    assert not stale, (
        "Baseline lists edges that no longer exist — delete them:\n  "
        + "\n  ".join(stale)
    )
