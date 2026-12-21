"""v2/agents/redgreen_framework.py — repair the test framework at the in-scope
red→green / reproduce-verify call sites when the upstream detector reports it as
the literal sentinel ``"unknown"``.

WHY THIS EXISTS (mitigation, NOT the root fix):
``agent.ci.ratchet.detect_test_command`` initializes ``framework="unknown"`` and,
on its CLAUDE.md fast-path (STEP 1), returns EARLY with the build/test commands
but WITHOUT ever setting ``framework`` — only its file-based branch (STEP 2) sets
it. On any tenant that always carries a materialized CLAUDE.md (e.g. Example),
every detect therefore returns ``framework="unknown"`` despite a concrete
``dotnet test`` / ``ng test`` command. Two downstream harms follow, because
``"unknown"`` is TRUTHY:
  * ``behavioral_redgreen.build_test_generation_prompt`` renders the literal
    instruction "Use unknown; place it where that framework discovers tests." —
    a poisoned hint to the test-writer.
  * the framework-keyed dotnet timeout in reproduce-verify never triggers
    (``"unknown" != "dotnet"``), so the 420s cold-build headroom is a no-op on
    the exact tenant it was written for.

The clean fix is one line in ``ratchet.py`` STEP 1 (set the framework before the
early return) — but ``ratchet.py`` is outside SISA's ``STAGE_PATHS`` (human-owned;
see the escalation in the PR). This module is the in-scope mitigation: it
re-derives the framework from the already-detected command and normalizes the
``"unknown"`` sentinel to a real token (or ``""`` so the downstream
``framework or default`` degrades gracefully instead of poisoning the prompt).

Pure — no I/O, no LLM. Callers inject the wrapped detect into
``prove_red_green`` / ``verify_bug_fix`` (both expose an injectable ``detect``).
"""

from __future__ import annotations

import re

# Ordered, TOKEN-BOUNDARY probes over the test command. Order matters: the most
# specific stack wins (e.g. ``ng test`` before a bare node runner). Boundaries
# stop false positives — ``npm run testing`` must NOT read as Angular, and
# ``cargo test`` must NOT read as Go.
_FRAMEWORK_PROBES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bdotnet\b"), "dotnet"),
    (re.compile(r"(?:^|\s)ng(?:\s|$)"), "angular"),
    (re.compile(r"\bvitest\b"), "vitest"),
    (re.compile(r"\bjest\b"), "jest"),
    (re.compile(r"manage\.py\s+test"), "django"),
    (re.compile(r"\bpytest\b"), "pytest"),
    (re.compile(r"\bgo\s+test\b"), "go"),
    (re.compile(r"\brspec\b"), "rspec"),
    (re.compile(r"\bphpunit\b"), "phpunit"),
    (re.compile(r"\b(?:mvn|gradle|gradlew)\b"), "java"),
)

# The values ratchet uses to mean "not detected".
_UNKNOWN = frozenset({"", "unknown"})


def infer_test_framework(test_cmd: str) -> str:
    """Best-effort framework token from a test command string.

    Returns ``""`` when nothing recognizable matches — the caller then falls
    back to a generic prompt ("the project's existing test framework"), never
    the poisoning ``"unknown"`` sentinel. Token-boundary matched.
    """
    cmd = (test_cmd or "").strip().lower()
    if not cmd:
        return ""
    for pat, fw in _FRAMEWORK_PROBES:
        if pat.search(cmd):
            return fw
    return ""


def normalize_detect(cmds: dict | None) -> dict:
    """Return a shallow copy of a ``detect_test_command`` result with the
    framework repaired.

    ONLY when the framework is missing/``"unknown"`` AND a test command is
    present do we re-derive it from that command. A result whose framework was
    already correctly detected (dotnet/node/django/python/…) is returned
    untouched — correctly-detected stacks are never rewritten.
    """
    out = dict(cmds or {})
    fw = str(out.get("framework") or "").strip().lower()
    test_cmd = str(out.get("test_cmd") or "").strip()
    if fw in _UNKNOWN and test_cmd:
        out["framework"] = infer_test_framework(test_cmd)
    return out
