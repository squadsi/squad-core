"""test_gate_rejects_guessed_analysis — GATE 1 must reject self-admitted guesses.

2026-06-25 fix. The analyzer, when it runs out of tool budget or Atlas
returns nothing, sometimes writes placeholder analysis from general
knowledge AND says so ("reconstructed from the atlas signatures... I
reached the tool budget before I could read the exact file body"). The
prompt forbids this but prompt rules aren't enforced — only a gate is.

validate_analysis now rejects such analyses deterministically, BEFORE the
LLM classifier (cheap), so the pipeline retries/escalates instead of
planning on a guess. These tells were taken verbatim from the real
filterCourses incident analysis.
"""
from __future__ import annotations

from v2.gates import validate_analysis

# A grounded analysis long enough to pass the length floor, used to build
# the "admits guessing" variants by appending a tell.
_BASE = (
    "Root cause: the filterCourses endpoint in MAS.Services/Services/"
    "APIService.cs around line 27119 applies the category filter only when "
    "filter.category (int[]) is non-empty. The browse page sends a numeric "
    "category id but the binding shape differs. " * 4
)


def test_rejects_reconstructed_from_signatures():
    text = _BASE + (
        "\n\nNote: I reached the tool budget before I could read the exact "
        "file body, so the snippets below are reconstructed from the atlas "
        "signatures. Map the variable names to whatever is already in your file."
    )
    ok, reason = validate_analysis(text)
    assert ok is False
    assert "self-admits" in reason or "reconstructed" in reason.lower()


def test_rejects_once_i_can_read():
    text = _BASE + "\n\nOnce I can read the actual files I will give exact line numbers."
    ok, reason = validate_analysis(text)
    assert ok is False


def test_rejects_could_not_read():
    text = _BASE + "\n\nUnfortunately I could not read the file, so this is my best guess."
    ok, reason = validate_analysis(text)
    assert ok is False


def test_empty_and_short_still_rejected():
    ok, _ = validate_analysis("")
    assert ok is False
    ok, _ = validate_analysis("too short")
    assert ok is False
