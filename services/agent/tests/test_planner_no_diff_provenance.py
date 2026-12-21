"""test_planner_no_diff_provenance.py — fuzzy no_diff must NEVER void a
failed gate (provenance gate on the planner ok-resolution).

The hole (independent adversarial review of the anchored-BLOCKED branch,
2026-08-21): the ok-resolution added for spec_3787efb7 forced `ok=True`
whenever a classified `no_diff`/`ask_user` outcome carried the gate's
`ok=False` on the same output. But the `no_diff` arm was OVER-BROAD: a
genuinely-FAILED analysis (GATE-1 refusal, chain exhaustion) whose failure
NARRATIVE happens to fuzzy-match `_plan_declares_no_changes` (broad
phrases incl. Arabic "بالفعل" / English "already contains") was flipped
into a SILENT "no changes needed" completion — the exact #397/#410/#424
dishonest-no-op class, in the single-project no_diff path that has NO
downstream honesty guard.

The fix: `_no_diff_authoritative` tracks the classification's provenance.
It is True ONLY when no_diff came from the RAW FIRST-LINE
`NO_CHANGES_NEEDED:` marker (`_detect_planner_marker` — incl. the
reanalysis / repair-loop / contract-loop / self-heal marker sites), and
False when it came from the fuzzy substring match. The resolution is
`(ask_user or (no_diff and _no_diff_authoritative)) and not ok_flag`, so:

  * FUZZY no_diff + ok=False  → main's fail-safe: honest hard-fail +
    retry, error trail preserved (these tests).
  * MARKER no_diff + ok=False → still resolves ok=True (the legit case
    the branch fixes; pinned here so the fix isn't silently reverted).

These tests run the REAL `_plan_milestone` with only the chain walk,
budget persistence, preread, and reanalysis detector mocked.
"""
from __future__ import annotations

import asyncio
import json
import os

# config.py sys.exits at first import when required env vars are absent
# (unit-CI sets all but DATABASE_URL). A dummy URL keeps the import alive;
# every DB touch on this path fails soft (flags/store print + default).
os.environ.setdefault(
    "DATABASE_URL", "postgresql://probe:probe@127.0.0.1:1/probe"
)
os.environ.setdefault("INTERNAL_WA_SECRET", "probe")
os.environ.setdefault("ADMIN_WEB_TOKEN", "probe")
os.environ.setdefault("CORS_ORIGINS", "http://localhost")

import pytest  # noqa: E402

from v2.agents.unified import UnifiedResult  # noqa: E402
from v2.orchestration.spec_pipeline import (  # noqa: E402
    _plan_declares_no_changes,
    _plan_milestone,
)

_GATE_ERROR = (
    "Analysis blocked: Refusal — GATE-1 free-text validation rejected the "
    "output; planner chain exhausted"
)

# Reviewer probe A — Arabic tool-failure narrative. "بالفعل" is in
# _NO_CHANGE_PHRASES, so the fuzzy detector fires on an honest FAILURE
# report ("I already tried reading the files but the call failed and the
# analysis never completed").
_FUZZY_AR_PLAN = json.dumps(
    {
        "machine_plan": {
            "files_to_modify": [],
            "files_to_create": [],
            "files_to_delete": [],
        },
        "executor_brief": "",
        "customer_summary": (
            "حاولت بالفعل قراءة الملفات لكن فشل الاستدعاء ولم يكتمل التحليل"
        ),
    },
    ensure_ascii=False,
)

# Reviewer probe B — English narrative; "already contains" is a fuzzy hit
# even though the sentence reports an INCOMPLETE analysis.
_FUZZY_EN_PLAN = json.dumps(
    {
        "machine_plan": {
            "files_to_modify": [],
            "files_to_create": [],
            "files_to_delete": [],
        },
        "executor_brief": "",
        "customer_summary": (
            "The target file may or may not already contains the guard, "
            "but tool calls kept timing out so the analysis never "
            "completed."
        ),
    }
)

# The legit case — raw first-line marker (authoritative provenance).
_MARKER_PLAN = (
    "NO_CHANGES_NEEDED: the requested guard is already implemented in "
    "the read path; no edits are required."
)


class _FakeAttempt:
    def __init__(self, payload):
        self.payload = payload
        self.model = "probe-model"
        self.provider = "probe"


class _FakeWalk:
    """Shape contract of brain.run_with_chain's return the planner reads:
    .ok / .error / .tried / .last_attempt.payload|.model."""

    def __init__(self, payload, error):
        self.ok = False
        self.error = error
        self.tried = ["probe-model"]
        self.last_attempt = _FakeAttempt(payload)


def _run_planner(monkeypatch, analysis_text: str) -> dict:
    """Run the real _plan_milestone with a mocked chain walk that returns a
    FAILED gate result (ok=False, error set) whose preserved analysis is
    `analysis_text` — the exact live shape (gate blocks output, analysis
    survives, classification then runs on the preserved text)."""
    import v2.brain as brain_mod
    import v2.gates as gates_mod
    import v2.orchestration.planner_preread as preread_mod
    import v2.planning_budget as pb

    payload = UnifiedResult(ok=False, error=_GATE_ERROR, analysis=analysis_text)

    async def _fake_walk(**_kw):
        return _FakeWalk(payload, _GATE_ERROR)

    async def _fake_preread(**_kw):
        return ""

    monkeypatch.setattr(brain_mod, "run_with_chain", _fake_walk)
    monkeypatch.setattr(
        gates_mod, "detect_plan_needs_reanalysis",
        lambda *a, **k: (False, "", ""),
    )
    monkeypatch.setattr(pb, "exhausted", lambda *a, **k: False)
    monkeypatch.setattr(pb, "persist", lambda *a, **k: None)
    monkeypatch.setattr(
        preread_mod, "build_source_preread_block", _fake_preread
    )

    async def _wa(*_a, **_k):
        pass

    return asyncio.run(
        _plan_milestone(
            session={
                "id": "sess_probe", "phone": "+10000000000",
                "channel": "whatsapp", "chat_id": "chat_probe",
                "tenant_id": "tenant_probe", "data": {},
            },
            milestone={
                "id": "ms_probe_0001", "project_id": "proj_probe",
                "tenant_id": "tenant_probe", "plan": "", "data": {},
            },
            todo={
                "id": "todo_probe_0001",
                "description": "sync the course read flow",
                "data": {"analysis": "prior analysis text"},
            },
            project={
                "id": "proj_probe", "name": "ProbeProject",
                "tenant_id": "tenant_probe",
            },
            wa_send=_wa,
        )
    )


# ── the trap is real: both narratives ARE fuzzy no-change hits ─────────


def test_probe_narratives_do_fuzzy_match_no_changes():
    """Sanity: these tests exercise the fuzzy arm, not a dead path. Both
    failure narratives trip _plan_declares_no_changes."""
    assert _plan_declares_no_changes(json.loads(_FUZZY_AR_PLAN)) is True
    assert _plan_declares_no_changes(json.loads(_FUZZY_EN_PLAN)) is True


# ── fail-closed: fuzzy no_diff + failed gate stays a HARD FAILURE ──────


@pytest.mark.parametrize(
    "plan_text", [_FUZZY_AR_PLAN, _FUZZY_EN_PLAN],
    ids=["arabic-narrative", "english-narrative"],
)
def test_fuzzy_no_diff_with_failed_gate_stays_hard_failure(
    monkeypatch, plan_text,
):
    """A genuine tool-failure narrative that fuzzy-matches a no-change
    phrase + gate ok=False must NOT become a silent 'no changes needed'
    completion. It keeps main's fail-safe: ok=False, error preserved."""
    res = _run_planner(monkeypatch, plan_text)

    assert not (res["ok"] and res["no_diff"]), (
        "FLIP HOLE REOPENED: a fuzzy-classified no_diff on a FAILED "
        "analysis resolved to ok=True — a genuinely-failed plan would "
        "silently complete as 'no changes needed' (the #397/#410/#424 "
        "dishonest-no-op class). The ok-resolution must gate no_diff on "
        "_no_diff_authoritative (raw first-line marker provenance only)."
    )
    assert res["ok"] is False
    assert res["error"], (
        "the gate's error trail must be preserved on the fuzzy path — "
        "do not wipe err_str for a non-authoritative no_diff"
    )
    assert _GATE_ERROR[:40] in res["error"]


# ── still-open door: MARKER no_diff + failed gate resolves ok=True ─────


def test_marker_no_diff_with_failed_gate_still_resolves_ok(monkeypatch):
    """The legit case the branch fixes (spec_3787efb7 class): a raw
    first-line NO_CHANGES_NEEDED marker is authoritative — the same
    output's stale gate ok=False must not void it."""
    res = _run_planner(monkeypatch, _MARKER_PLAN)

    assert res["ok"] is True, (
        "authoritative (raw first-line marker) NO_CHANGES_NEEDED + gate "
        "ok=False must still resolve ok=True — the provenance gate must "
        "not disable the legitimate ok-resolution"
    )
    assert res["no_diff"] is True
    assert res["error"] == ""
