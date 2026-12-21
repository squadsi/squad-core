"""idle-gate-ignore-awaiting-human (owner 2026-11-08 14:44): sessions waiting on a person
never block the deploy guard / idle gate; running work still does. Synthetic fixtures."""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from reliability import deploy_guard as dg  # noqa: E402
from v2 import states  # noqa: E402


def test_human_waits_are_idle_by_default(monkeypatch):
    for s in ("waiting_for_continue_or_new", "waiting_for_project_choice", "waiting_for_clarification",
              "awaiting_clarification", "spec_pending_approval", "spec_awaiting_planner_answer"):
        assert states.idle_for_gate(s), s
    for s in ("spec_executing_parallel", "spec_generating", "awaiting_ci", "intake", "planning", ""):
        assert not states.idle_for_gate(s), s


class _DB:
    def __init__(self, steps, sessions):
        self.steps, self.sessions = steps, sessions

    def fetch_all(self, sql, params):
        return self.steps if "FROM epic_specs" in sql else [r for r in self.sessions if r["state"] in params[0]]
