"""Business acceptance rules (Squad fix C, 2026-11-17): before planning, Squad writes the request's acceptance
rules from the code's existing rules, well-known domain practice (each with a why) and the request itself;
must rules bind the planner and the executor, the journey verifier (fix #1) asserts the testable ones, and the
PR body lists them in a ✅/❌ table. ONE question when a business decision is open and its default is unsafe.

  practice.py    PURE  domain practice table (funnel, pricing, payment, booking, subscription, inventory, assessment)
  code_rules.py  PURE  rules the code already enforces (validators, publish rules, DB constraints)
  rules.py       PURE  merge / normalize / the ONE question / planner, executor, journey and PR renderings
  io.py                code index reads, the model call, storage on the session + spec, the hooks

(default on), business-rules-ask (default on); "off" in the flag store = rollback.
"""
from __future__ import annotations
