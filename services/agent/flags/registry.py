"""flags/registry.py — the SQ_* flag registry.

The data lives in flags/registry.json (one object per flag):

    SQ_<NAME>: {type: int, default: 300, category: internal, area: queue,
               description: What it controls, in one sentence, and when to change it.}

category: "operator" (a setting a self-hosting operator may change; also needs "values" =
allowed values / unit / default, and is listed on the generated Configuration reference) or
"internal" (tuning knob, documented here only). Rules, all enforced by tests:
  * tests/test_code_ratchets.py — every SQ_* read in services/agent is registered;
  * tests/test_flag_registry_schema.py — every entry has category/area/description (+ values
    for operator flags) and is still read somewhere (dead flags are deleted, not documented).
A rollout / kill-switch flag is temporary: once the rollout is finished, inline the winning
branch and delete the flag (scripts/flags/settle_flags.py does the mechanical part).
"""
from __future__ import annotations

import json
import pathlib

FLAGS: dict[str, dict] = json.loads((pathlib.Path(__file__).with_name("registry.json")).read_text())
