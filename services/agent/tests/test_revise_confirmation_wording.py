"""Regression for the 2026-09-09 revise-confirmation wording bug.

Background
==========
When a customer clicks 📝 Revise on a plan and types a note that is itself a
scope *narrowing* (e.g. "only backend"), the confirmation used to read:

    *Update the whole plan with: "Only backend"?*

That reads backwards — "*update the WHOLE plan*" contradicts the customer's own
"ONLY backend", and "with: '…'" makes it sound like the literal text gets
injected into the plan. Founder flagged it as nonsense.

After
=====
Both revise-confirmation gates (`_open_confirmation_window` and the stage
analyses/plans gate) now echo the customer's OWN words as the requested change
on their own line, without asserting a scope claim that fights the note:

    *Got it — I'll revise the plan:*
    _"only backend"_
    Send ✅ to apply, or ❌ to keep things as they are.

These are source-level pins (the message builders need a live orchestrator +
DB session to invoke, and the module uses 3.10+ union syntax that won't import
on the 3.9 test venv), matching tests/test_resumer_last_executor_signal.py.
"""
from __future__ import annotations

import os

_SRC_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "v2", "orchestration", "spec_orchestrator.py",
)


def _src() -> str:
    # 2026-10-21: the gate prompts moved to confirm_prompts.py (session-language
    # rendering); pin both files so the wording can't regress in either.
    out = ""
    for path in (_SRC_PATH, os.path.join(os.path.dirname(_SRC_PATH), "confirm_prompts.py")):
        with open(path, encoding="utf-8") as fh:
            out += fh.read()
    return out


def test_revise_confirmation_no_longer_reads_backwards():
    """The backwards 'Update … with: "{note}"?' framing must be gone from the
    revise-confirmation gates. If it comes back, a scope-narrowing note like
    'only backend' produces the self-contradicting 'Update the whole plan
    with: only backend'."""
    src = _src()
    assert 'Update {scope_label}{with_note}' not in src, (
        "spec-level revise confirmation regressed to 'Update {scope_label} "
        "with: {note}' — reads backwards against a narrowing note. See "
        "test_revise_confirmation_wording.py."
    )
    assert 'Update the {subject}{scope_txt} with' not in src, (
        "stage (analyses/plans) revise confirmation regressed to 'Update … "
        "with: {note}' — reads backwards against a narrowing note."
    )


def test_revise_confirmation_echoes_note_on_its_own_line():
    """Both gates should present the customer's note as their requested change
    on its own line, so it never contradicts a scope label."""
    src = _src()
    # Plan-level gate
    assert "*Got it — I'll revise the plan{where}:*" in src, (
        "spec-level revise confirmation no longer echoes the note cleanly "
        "(expected 'Got it — I'll revise the plan{where}:' then the note)."
    )
    # Stage analyses/plans gate
    assert "*Got it — I'll revise the {subject}{scope_txt}:*" in src, (
        "stage revise confirmation no longer echoes the note cleanly."
    )
    # The note itself is rendered on its own italic line in both gates.
    assert src.count('f"_“{note}”_\\n"') >= 2, (
        "expected both revise gates to render the customer note on its own "
        "italic line ('_“{note}”_')."
    )
