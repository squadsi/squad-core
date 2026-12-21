"""test_discovery_force_emit_tool_choice — 2026-05-27.

Pins the fix for the 2026-05-26 runaway: when discovery injects a
"Output the DiscoveryReport JSON now" prose message (because deadline
hit, confidence-threshold met, can_emit=true, or extension cap), the
NEXT litellm call must pass `tool_choice="none"` — not `"auto"`.

Without this, the LLM ignores the prose and keeps calling tools.
Observed: rounds 4–7 wasted ~6 min after both deadline_forced AND
can_emit=true fired at round 3 / round 6 respectively.

Source-level tests (read agent.py as text) — immune to sys.modules
pollution from upstream test order. They verify the WIRING, not the
runtime path, which is what catches regressions like "someone added
a 4th force-emit site and forgot the flag".
"""
from __future__ import annotations

import re
from pathlib import Path

AGENT_PY = Path(__file__).resolve().parents[1] / "v2" / "agents" / "discovery" / "agent.py"


def _source() -> str:
    return AGENT_PY.read_text(encoding="utf-8")


def test_force_emit_flag_defined():
    """The `force_emit_next` flag exists in the discovery loop init.
    If a refactor removes it, the tool_choice toggle silently breaks."""
    src = _source()
    assert "force_emit_next = False" in src, (
        "force_emit_next flag missing from discovery loop init — "
        "tool_choice toggle will not fire"
    )


def test_tool_choice_uses_force_emit_flag():
    """The litellm kwargs must consult `force_emit_next` to pick
    `tool_choice`. Hardcoded `"auto"` is the pre-fix bug."""
    src = _source()
    # The fix builds tool_choice from the flag, then consumes it. Since
    # 2026-07-13 the force-emit value comes from the PROVIDER-AWARE helper
    # (_force_emit_tool_choice: "none" everywhere, "auto" on Bedrock which
    # rejects "none") instead of a hardcoded "none" — see
    # test_discovery_bedrock_tool_choice.py for that regression.
    assert re.search(
        r'_tc\s*=\s*\(_force_emit_tool_choice\(_attempt_model\)\s*'
        r'\n?\s*if\s+force_emit_next\s+else\s+"auto"\)',
        src,
    ), "tool_choice ternary not found — fix may have been reverted"
    # Flag must be consumed (reset) so it only affects the immediate
    # next call, not every subsequent one.
    assert "force_emit_next = False  # consumed" in src, (
        "force_emit_next not reset after consumption — flag would "
        "stick on `none` forever after the first force-emit"
    )
    # And the kwargs dict must reference the resolved variable, not
    # the old hardcoded literal.
    assert '"tool_choice": _tc,' in src, (
        "litellm kwargs still uses a hardcoded tool_choice literal"
    )
    assert '"tool_choice": "auto",' not in src, (
        "hardcoded tool_choice=\"auto\" still present — the runaway "
        "is back"
    )


def test_force_emit_flag_set_at_deadline():
    """When wall-clock deadline fires, `force_emit_next = True` must
    be set alongside `deadline_forced = True`. Otherwise the next
    round still gets tool_choice='auto' and the model ignores the
    deadline prose."""
    src = _source()
    # Find the deadline-injection block.
    m = re.search(
        r"if elapsed > DEADLINE_SECONDS and not deadline_forced:\s*\n"
        r"\s*deadline_forced = True\s*\n"
        r"\s*force_emit_next = True",
        src,
    )
    assert m, (
        "deadline-forced branch does not set force_emit_next=True — "
        "next round will allow tool calls and ignore the deadline"
    )


def test_force_emit_flag_set_at_confidence_threshold():
    """When the confidence-check sees confidence>=threshold OR
    can_emit=true, force_emit_next must be set. This is the exact
    bug that wasted rounds 6→8 in the 2026-05-26 log."""
    src = _source()
    m = re.search(
        r"if confidence >= CONFIDENCE_THRESHOLD or can_emit:\s*\n"
        r"\s*force_emit_next = True",
        src,
    )
    assert m, (
        "confidence-threshold-met branch does not set "
        "force_emit_next=True — the LLM can ignore "
        "'Do not call any more tools'"
    )


def test_force_emit_flag_set_at_extension_cap():
    """When MAX_BUDGET_EXTENSIONS is exhausted, the loop injects
    'Extension cap reached. Output now.' — that path also needs the
    flag set, or the LLM keeps tool-calling past the cap."""
    src = _source()
    # The pattern: force_emit_next=True immediately before the
    # extension-cap prose injection.
    m = re.search(
        r"force_emit_next = True\s*\n"
        r"\s*messages\.append\(\{\s*\n"
        r"\s*\"role\":\s*\"user\",\s*\n"
        r"\s*\"content\":\s*\(\s*\n"
        r"\s*\"Extension cap reached\.",
        src,
    )
    assert m, (
        "extension-cap branch does not set force_emit_next=True"
    )


def test_confidence_threshold_default_is_72():
    """Per 2026-05-27 decision: default loop-gate confidence is 72
    (was 80). The empirical validator (report_validator) is the real
    grounding signal; the LLM self-report is poorly calibrated, so
    the loop-gate is lowered to match typical over-claim bias."""
    src = _source()
    m = re.search(
        r'CONFIDENCE_THRESHOLD\s*=\s*int\(os\.getenv\(\s*'
        r'"SQ_DISCOVERY_CONFIDENCE_THRESHOLD",\s*"(\d+)"',
        src,
    )
    assert m, "CONFIDENCE_THRESHOLD declaration not found"
    assert m.group(1) == "72", (
        f"default CONFIDENCE_THRESHOLD is {m.group(1)}, expected 72 "
        f"(was 80 pre-2026-05-27)"
    )
