"""test_planner_repair_marker_none_plan — the PLAN_REPAIR loop must never
null out `_plan_obj` when it adopts a marker-only repair outcome.

Live defect (spec_a92978d9b3eb4a19 todo #4 "adjust the proxy timeout for the
granted-certificates report route", milestone ms_7a516032871b47f9, crashed
2026-10-01 12:03:34 UTC → spec finished partial_success). CloudWatch
/squadcode/agent:

    [planner] PLAN_REPAIR attempt 1 → NO_CHANGES_NEEDED (milestone=ms_7a5160328)
    Traceback (most recent call last):
      File "/app/v2/orchestration/spec_pipeline.py", line 3829, in _plan_milestone
        (_plan_obj.get("customer_summary") or "")
    AttributeError: 'NoneType' object has no attribute 'get'

Root: `_plan_milestone` opens `if _plan_obj is not None:` on the INITIAL parsed
plan (a valid-JSON empty machine_plan). Inside that branch the empty-plan
PLAN_REPAIR loop re-prompts; its directive invites a BARE first-line escape
marker (`NO_CHANGES_NEEDED:` / `ASK_USER:` / `BLOCKED`). `_detect_planner_marker`
fires on that plain text, but `_parse_plan_json` returns None (not JSON), so the
three adopt branches set `_plan_obj = _repair_obj` (== None) and clear
`_empty_machine_plan`. The branch then continues to the customer-summary scan,
which dereferences `_plan_obj.get(...)` → AttributeError. The function-level
`except` swallows it into a failed milestone (ok=False, the AttributeError on
last_error) — a dishonest infra-failure for a planner outcome that was actually
valid.

Fix: the three adopt branches coerce `_plan_obj = _repair_obj or {}` — a
marker-only outcome is an EMPTY structured plan object (its result is carried by
the no_diff/ask_user/blocked flags + reason strings), never None.

RED (pre-fix): the function-level except catches the crash → returned dict has
ok=False, no_diff=False, "AttributeError" in error. GREEN (post-fix): the loop
resolves the marker outcome cleanly → ok=True, no_diff=True (or ask_user=True),
no AttributeError. These tests run the REAL `_plan_milestone` with only the
chain walk, the repair re-prompt, preread, budget and reanalysis mocked.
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


from v2.agents.unified import UnifiedResult  # noqa: E402
from v2.orchestration.spec_pipeline import _plan_milestone  # noqa: E402

# Initial plan: a valid-JSON EMPTY machine_plan with a phrase-free summary so
# none of the pre-loop reclassify arms (no-change / ask_user / blocked) fire →
# `_empty_machine_plan=True` survives to the PLAN_REPAIR loop.
_EMPTY_PLAN_JSON = json.dumps(
    {
        "machine_plan": {
            "files_to_modify": [],
            "files_to_create": [],
            "files_to_delete": [],
        },
        "executor_brief": "",
        "customer_summary": "",
    }
)

# The repair re-prompt returns a BARE first-line marker — plain text, NOT JSON,
# so `_parse_plan_json` returns None while `_detect_planner_marker` fires. This
# is the exact live shape that nulled `_plan_obj`.
_REPAIR_NO_CHANGES = (
    "NO_CHANGES_NEEDED: the proxy timeout is already configured for the "
    "granted-certificates report route; no edits are required."
)
_REPAIR_ASK_USER = (
    "ASK_USER: which proxy tier serves the granted-certificates report "
    "route — the public edge or the internal gateway?"
)


class _FakeAttempt:
    def __init__(self, payload):
        self.payload = payload
        self.model = "probe-model"
        self.provider = "probe"


class _FakeWalk:
    """Shape of brain.run_with_chain's return the planner reads: .ok / .error /
    .tried / .last_attempt.payload. A CLEAN (ok=True) empty-plan walk so we
    exercise the repair loop, not the failed-gate provenance path."""

    def __init__(self, payload):
        self.ok = True
        self.error = ""
        self.tried = ["probe-model"]
        self.last_attempt = _FakeAttempt(payload)


def _run_repair(monkeypatch, repair_text: str) -> dict:
    """Run the real `_plan_milestone`: initial walk → clean empty plan; the
    PLAN_REPAIR re-prompt (run_unified_analysis) → `repair_text` (a bare
    marker). Returns the milestone result dict."""
    import v2.agents.unified as unified_mod
    import v2.brain as brain_mod
    import v2.gates as gates_mod
    import v2.orchestration.planner_preread as preread_mod
    import v2.planning_budget as pb

    init_payload = UnifiedResult(ok=True, error="", analysis=_EMPTY_PLAN_JSON)

    async def _fake_walk(**_kw):
        return _FakeWalk(init_payload)

    async def _fake_repair(**_kw):
        # Fresh object per call — the loop mutates `.analysis` on the adopted
        # result.
        return UnifiedResult(ok=True, error="", analysis=repair_text)

    async def _fake_preread(**_kw):
        return ""
    monkeypatch.setattr(brain_mod, "run_with_chain", _fake_walk)
    # The repair loop binds run_unified_analysis via a call-time local import
    # (`from v2.agents.unified import run_unified_analysis`), so patching the
    # module attribute before the call takes effect.
    monkeypatch.setattr(unified_mod, "run_unified_analysis", _fake_repair)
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
                "description": "adjust the proxy timeout for the report route",
                "data": {"analysis": "prior analysis text"},
            },
            project={
                "id": "proj_probe", "name": "ProbeProject",
                "tenant_id": "tenant_probe",
            },
            wa_send=_wa,
        )
    )
