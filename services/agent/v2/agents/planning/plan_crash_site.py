"""v2/agents/planning/plan_crash_site.py — a compact crash-site locator for the
planner's top-level crash handler.

WHY (SISA 2026-10-03, spec_a92978d9b3eb4a19):
  A certificates-report milestone crashed in planning with
  `data.plan_error == data.last_error == "AttributeError: 'NoneType' object has
  no attribute 'get'"` (planning_rounds_total=16) and terminal-failed. That bare
  string is the ONLY durable record of the crash: the one catch that formats it —
  `_plan_milestone`'s top-level `except Exception` in spec_pipeline.py — does a
  `traceback.print_exc()` to CloudWatch and then persists just `{type}: {msg}`.
  CloudWatch is purged within days (the admin spec-events trace returns empty for
  this spec), so the root `.get`-on-None line was eaten permanently and the fix
  became un-localizable across a ~2,900-line function. Every future occurrence of
  this recurring crash class would be equally blind.

THE FIX (this module): append a compact ` @ file:line in func` locator for the
DEEPEST frame of the caught exception to the persisted error string, so the
milestone row itself records WHERE planning crashed even after logs rotate — then
the real root fix is a one-cycle, high-confidence change instead of a blind guess.

Deliberately NOT a behaviour change: the milestone still fails exactly as before;
only the human-/SISA-facing error TEXT gains a suffix. The suffix is
classification-SAFE by construction — a `file:line in func` locator's tokens are
Python identifiers + a dotted filename + an int, none of which can contain a
space, while every multi-word `_classify_failure_cause` pattern ("planner
blocked", "analysis blocked", "no heartbeat in", "exit status 1", "sweep marked
failed", "machine_plan has no", "all repos for project", …) carries a space.
Appending the suffix therefore can NEVER introduce a new pattern match, so the
spec's `failure_cause` attribution is untouched (no Goodhart on the metric SISA
is judged by — we enrich the symptom, never the classification).

Pure + I/O-free + fail-open: never raises, returns "" when no traceback is
available. py3.9-safe (no `X | None` runtime annotations) so it imports without
the heavy pipeline chain and can be unit-tested offline.
"""
from __future__ import annotations

import os
import traceback
from typing import Optional


def crash_site_suffix(exc: Optional[BaseException]) -> str:
    """Return ` @ <basename>:<lineno> in <func>` for the deepest frame of `exc`'s
    traceback, or "" when there is no usable traceback. Never raises.

    The leading space + `@` make it a safe suffix to concatenate onto the
    existing `f"{type(e).__name__}: {str(e)[:N]}"` crash string. Classification
    safe (see module docstring): contains no space-delimited phrase that could
    match a multi-word failure-cause pattern."""
    try:
        if exc is None:
            return ""
        frames = traceback.extract_tb(exc.__traceback__)
        if not frames:
            return ""
        f = frames[-1]
        base = os.path.basename(f.filename or "") or "?"
        name = f.name or "?"
        return f" @ {base}:{f.lineno} in {name}"
    except Exception:  # noqa: BLE001 — locating the crash must never itself crash
        return ""


__all__ = ["crash_site_suffix"]
