"""test_no_change_verified_grounding_tripwire.py — the grounding WALL.

`no_change_verified=True` exempts a no-op milestone from the empty-completion
guard's suspect_no_change accusation. Its ENTIRE value is that the PIPELINE
stamps it from disk evidence (v2/no_change_evidence.verify_no_change) — the
executing LLM already abuses NO_CHANGES_NEEDED as an escape hatch, so any
future code path that sets the flag from model self-report (or
unconditionally) silently reopens that hatch and turns the guard off.

This test greps PRODUCTION code (same walk as the code-health ratchets —
tests/ excluded: fixtures legitimately construct rows carrying the key as
INPUT to pure functions) and fails if:
  * any file other than claude_runner.py assigns the flag True, or
  * claude_runner.py has more than the ONE GATE-3 stamp, or
  * that stamp is not gated on the verifier's result, or
  * the verifier loses its inspect_calls >= 1 precondition, or
  * GATE-3 stops feeding the verifier the real inspection count.

tests/ is SISA-denied (observability/self_dev_scope.DENY_PATHS), so the
self-fix lane cannot rewrite this wall.
"""
from __future__ import annotations

import pathlib
import re

from observability.code_health import _prod_files, agent_root

# Built by concatenation so this file can never match its own patterns.
_KEY = "no_change" + "_verified"
_TRUE_ASSIGN_RES = [
    # d["no_change_verified"] = True
    re.compile(r"""['"]""" + _KEY + r"""['"]\s*\]\s*=\s*True\b"""),
    # {"no_change_verified": True, ...}
    re.compile(r"""['"]""" + _KEY + r"""['"]\s*:\s*True\b"""),
    # no_change_verified=True (kwarg / bare assignment)
    re.compile(r"""\b""" + _KEY + r"""\s*=\s*True\b"""),
    # setdefault("no_change_verified", True) / __setitem__(..., True) / dict(..., True)
    # — the comma form (fable independent review 2026-08-20; setdefault walked
    # straight through the first three).
    re.compile(r"""['"]""" + _KEY + r"""['"]\s*,\s*True\b"""),
]

_ROOT = agent_root()
_RUNNER = _ROOT / "claude_runner.py"
_VERIFIER = _ROOT / "v2" / "no_change_evidence.py"


def _true_assign_lines(src: str) -> list[int]:
    hits: list[int] = []
    for i, line in enumerate(src.splitlines(), start=1):
        if any(rx.search(line) for rx in _TRUE_ASSIGN_RES):
            hits.append(i)
    return hits


def test_only_gate3_may_stamp_no_change_verified_true():
    offenders: list[str] = []
    runner_hits: list[int] = []
    for f in _prod_files(_ROOT):
        try:
            src = f.read_text()
        except UnicodeDecodeError:
            continue
        if _KEY not in src:
            continue
        hits = _true_assign_lines(src)
        if not hits:
            continue
        if f == _RUNNER:
            runner_hits = hits
            continue
        rel = str(f.relative_to(_ROOT))
        offenders.append(f"{rel}: lines {hits}")
    assert not offenders, (
        "GROUNDING TRIPWIRE: no_change_verified=True assigned outside the "
        "GATE-3 stamp — a self-report path would exempt unverified no-ops "
        "from the empty-completion guard:\n  " + "\n  ".join(offenders)
        + "\n  → the flag may ONLY be stamped in claude_runner.py GATE-3, "
        "fed by v2/no_change_evidence.verify_no_change."
    )
    assert len(runner_hits) == 1, (
        f"GROUNDING TRIPWIRE: expected exactly ONE GATE-3 stamp of "
        f"{_KEY}=True in claude_runner.py, found lines {runner_hits}."
    )


def test_gate3_stamp_is_gated_on_the_disk_verifier():
    src = _RUNNER.read_text()
    hits = _true_assign_lines(src)
    assert len(hits) == 1, f"expected one stamp site, got {hits}"
    lines = src.splitlines()
    stamp_ln = hits[0]
    window = "\n".join(lines[max(0, stamp_ln - 13):stamp_ln])
    # The stamp must sit under `if <verifier result>.get("verified") is True:`
    assert re.search(r"""\.get\(\s*['"]verified['"]\s*\)\s*is\s+True""",
                     window), (
        "GROUNDING TRIPWIRE: the GATE-3 stamp is no longer guarded by the "
        "verifier's verified-is-True check (window before the stamp:\n"
        + window + "\n)"
    )
    # …and that result must come from the real verifier, fed the real
    # inspection count (never a model-supplied value).
    assert re.search(
        r"verify_no_change\s*(?:as\s+\w+\s*)?", src
    ) and re.search(r"\(\s*final_text[^)]*_inspect_calls[^)]*\)", src), (
        "GROUNDING TRIPWIRE: GATE-3 no longer calls "
        "verify_no_change(final_text…, _inspect_calls) — the stamp lost its "
        "grounding source."
    )


def test_verifier_keeps_the_inspection_precondition():
    src = _VERIFIER.read_text()
    assert re.search(r"n_inspect\s*<\s*1", src) and "no_inspection" in src, (
        "GROUNDING TRIPWIRE: v2/no_change_evidence.py lost the "
        "inspect_calls >= 1 precondition — a claim with zero workspace reads "
        "must never verify."
    )
    # And the verifier file itself must still be on the self-dev deny-list.
    from observability.self_dev_scope import is_denied
    assert is_denied("v2/no_change_evidence.py"), (
        "GROUNDING TRIPWIRE: v2/no_change_evidence.py fell off DENY_PATHS — "
        "the self-fix lane could edit its own no-op proof."
    )


def test_tripwire_walk_actually_sees_the_stamp_file():
    # Guard the guard: if the prod-file walk ever stops covering
    # claude_runner.py (or the verifier), the tripwire would pass vacuously.
    prod = set(_prod_files(_ROOT))
    assert _RUNNER in prod and _VERIFIER in prod, (
        "GROUNDING TRIPWIRE: the prod-code walk no longer covers "
        "claude_runner.py / v2/no_change_evidence.py — tripwire is blind."
    )
    assert pathlib.Path(_RUNNER).exists() and pathlib.Path(_VERIFIER).exists()
