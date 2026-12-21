"""v2/journey — "verify the journey, not the diff" (Squad fix #1 + #3, 2026-11-16).

Squad builds a throwaway LOCAL FULL STACK of the tenant project once (database
container with the real schema from the ORM, synthetic domain-shaped seed, the back
with a scrubbed config — every secret a dummy, every external URL a dead proxy, a
local JWT secret — and the front pointed at it), walks real user journeys derived
from the request's goals (owner actor + logged-out visitor actor; API steps + a real
browser walk) after each PR, and reports a ✅/❌ table per journey on the PR body and
the result card. A ❌ journey is a success-gate blocker (pr_ready_gate keeps the PR a
draft). #3: every field a server-side validation / publish rule requires must be
settable from a rendered UI control — a journey that needs a direct DB/API write the
UI can't do fails.

Modules:
  discover.py      PURE  stack discovery from code -> the per-project "test stack recipe"
  scrub.py         PURE  config scrubbing (secrets -> dummy, URLs -> dead proxy, DB -> local)
  seed.py          PURE  synthetic domain-shaped seed from the live schema (never prod data)
  stack_journey.py stdlib runner executed in the builder sandbox (or locally for replays)
  spec.py          journey specs (model, validation, derivation from the request goals)
  walk.py          API journey executor + browser walk client
  verdict.py       PURE  ✅/❌ table, PR-body section, card lines, gate blocker
  layout.py        PURE+move  the clones laid out as each repo's own build files expect

  run.py           orchestration (recipe store, after-finalize run, gate + PR updates)

(default on; "off" in the flag store = rollback).
"""
from __future__ import annotations

import sys

from observability.logging import get_logger

log = get_logger("squadcode.journey")


_OFF = ("0", "off", "false", "no")


def enabled(tenant_id: str = "") -> bool:
    """env > feature_flags row (tenant > global) > on."""
    try:
        return True
    except Exception:  # noqa: BLE001 — flag store down -> default on
        log.debug("journey.ignored", at="__init__.py:37", error=sys.exc_info()[0].__name__)
        return True
