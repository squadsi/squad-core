"""The planner must ground the plan in existing conventions + the real deliverable.

2026-09-11 (spec_d489ce): the plan for a "download certificate" was shape-blind
("add GET endpoint"), so the executor_brief it produced returned a raw JSON DB
row with no auth. This is the upstream twin of the executor rule (PR #484): make
the PLAN itself specify the deliverable shape + auth, matched to siblings, so the
executor_brief the executor reads verbatim is already correct.

Source-level pins (file-read; unified.py won't import under 3.9's runtime unions).
"""
import os

_AGENT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_UNIFIED = os.path.join(_AGENT, "v2", "agents", "unified.py")


def _src():
    with open(_UNIFIED, encoding="utf-8") as f:
        return f.read()


def test_plan_grounding_rule_present():
    s = _src()
    assert "Ground the plan in what EXISTS before you write the brief" in s


def test_requires_sibling_shape_match_in_brief():
    s = _src()
    assert "INSPECT a " in s and "SIBLING" in s
    assert "executor_brief" in s
    assert "file/attachment download vs a shaped DTO" in s


def test_requires_auth_parity_in_plan():
    s = _src()
    assert "never plan an unauthenticated endpoint that returns user" in s


def test_requires_real_deliverable():
    s = _src()
    assert "Plan the REAL deliverable" in s
    assert "a 'download' " in s and "returns the FILE/artifact" in s


def test_forbids_guessing_id_in_brief():
    s = _src()
    assert "never GUESS it in the brief" in s


def test_rule_sits_in_planner_output_contract():
    # It must live in the Planner Output block (before the escape hatches), so
    # every plan gets it — not buried elsewhere.
    s = _src()
    i_out = s.index("## Planner Output")
    i_rule = s.index("Ground the plan in what EXISTS before you write the brief")
    i_hatch = s.index("Escape hatches (still call `submit_plan`")
    assert i_out < i_rule < i_hatch
