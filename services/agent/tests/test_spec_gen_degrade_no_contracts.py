"""Regression for the 2026-07-09 I1 degrade fix (prod session 8a50d8f7).

THE INCIDENT
------------
A customer's cross-project spec (2 projects: v1API backend + Panel
frontend) ran spec_generation on Sonnet 5 for 662s (~11 min) and was
then HARD-REJECTED:

    spec_gen ... validation retry STILL invalid
    (multi_project_requires_contracts: spec touches 2 distinct projects
    but emitted zero contracts ...) — rejecting

The customer got NOTHING. Root cause: `_validate_spec_json` hard-fails
a ≥2-project / zero-contract spec on the assumption that the failure
walks the chain to a stronger model (Sonnet) that reliably emits
contracts. Sonnet 5 is now the PRIMARY spec_gen model — there is no
stronger model to walk to, so the reject became a silent total
failure. This violates the standing I1 rule: the contract gate must
NEVER reject the customer; a "block" is an INTERNAL redo.

THE FIX
-------
The finalize-time cross-project enforce+repair net (PR #127) now
catches and repairs cross-project ghost/drift at finalize, so spec_gen
no longer needs to hard-reject on missing contracts. On the FINAL
validation attempt, when `multi_project_requires_contracts` is the SOLE
remaining blocking error, spec_gen DEGRADES: it accepts the spec, sets
a durable `contracts_degraded=True` flag, logs a structured warning,
and leans on the finalize net — instead of rejecting.

These tests lock:
  1. `_error_is_only_missing_contracts` classification (the guard).
  2. A 2-project / zero-contract spec is ACCEPTED after the retry
     (ok=True), with the degrade flag set + a warning logged — NOT
     rejected (I1 honored).
  3. A spec with a DIFFERENT sole error (missing intent) still REJECTS.
  4. A single-project / zero-contract spec is unaffected (no degrade).
  5. The first attempt still nudges (does NOT degrade immediately).
"""

from __future__ import annotations

import v2.agents.spec_generator as sg
from v2.agents.spec_generator import _error_is_only_missing_contracts

# ── (1) the classification guard ─────────────────────────────────────────


def test_only_missing_contracts_true_for_canonical_error():
    """The exact prod error string classifies as missing-contracts-only."""
    err = (
        "multi_project_requires_contracts: spec touches 2 distinct "
        "projects but emitted zero contracts. Cross-project HTTP "
        "boundaries MUST be declared ..."
    )
    assert _error_is_only_missing_contracts(err) is True


def test_only_missing_contracts_false_for_other_errors():
    """Any OTHER validation error class must NOT degrade — those are
    genuinely broken specs and must still reject."""
    assert _error_is_only_missing_contracts("intent missing or not a string") is False
    assert _error_is_only_missing_contracts("todo[0]: description missing") is False
    assert _error_is_only_missing_contracts(
        "contract validation failed — todo_idx=-1 out of range"
    ) is False
    assert _error_is_only_missing_contracts(
        "dag[0].prerequisite=5 out of range (spec has 2 todos)"
    ) is False
    assert _error_is_only_missing_contracts("") is False
    assert _error_is_only_missing_contracts("spec is not a dict") is False


def test_only_missing_contracts_ignores_trailing_detail():
    """Classification keys on the LEADING token — the long trailing
    corrective instruction after the colon must not change the class."""
    assert _error_is_only_missing_contracts(
        "multi_project_requires_contracts: whatever the rest says"
    ) is True


# ── end-to-end generate_spec harness ─────────────────────────────────────

_TWO_PROJECT_NO_CONTRACTS = {
    "intent": "wire the panel to the new v1API endpoint",
    "scope_hint": "sprint",
    "projects": {
        "proj_v1api": {"role": "edit", "why": "backend", "expected_change": "x"},
        "proj_panel": {"role": "edit", "why": "frontend", "expected_change": "y"},
    },
    "todos": [
        {"title": "add endpoint", "description": "add POST /v1/things",
         "edit_project_ids": ["proj_v1api"]},
        {"title": "call endpoint", "description": "fetch /v1/things",
         "edit_project_ids": ["proj_panel"]},
    ],
    "acceptance_criteria": ["it works"],
    "confidence": 0.9,
    "reasoning": "clear cross-project feature",
    "contracts": [],
}

_PROJECTS = [
    {"id": "proj_v1api", "name": "v1API"},
    {"id": "proj_panel", "name": "Panel"},
]


class _RecordingLogger:
    """Stand-in for the structlog logger — records .warning() events."""

    def __init__(self) -> None:
        self.warnings: list[tuple[str, dict]] = []

    def warning(self, event: str, **kw):  # noqa: D401
        self.warnings.append((event, kw))

    def info(self, *a, **kw):
        pass

    def error(self, *a, **kw):
        pass


def _install_common_stubs(monkeypatch, *, rec_logger):
    """Neutralize the moving parts of generate_spec that aren't under
    test: model resolution, result logging, structured logger, and the
    submit_spec tool (so the fake LLM's `parsed` is used directly)."""
    import claude_runner
    import observability.logging as obs_logging
    import v2.brain as brain
    import v2.tool_schemas as tool_schemas

    monkeypatch.setattr(claude_runner, "_get_litellm_model",
                        lambda *_a, **_k: ("test-model", "test-provider"),
                        raising=False)
    monkeypatch.setattr(claude_runner, "model_out_limit",
                        lambda *_a, **_k: 8000, raising=False)
    monkeypatch.setattr(brain, "_log_llm_result", lambda *a, **k: None,
                        raising=False)
    monkeypatch.setattr(obs_logging, "get_logger", lambda *_a, **_k: rec_logger,
                        raising=False)
    # Disable the submit_spec tool path so the fake LLM's `parsed` dict is
    # consumed directly (no tool-call reconstruction).
    monkeypatch.setattr(tool_schemas, "submit_spec_tool_enabled",
                        lambda: False, raising=False)


def _make_fake_llm(responses):
    """Returns a fake _llm_structured_call that yields `responses` in
    order, repeating the last one for any further calls."""
    calls = {"n": 0}

    def _fake(**_kwargs):
        i = min(calls["n"], len(responses) - 1)
        calls["n"] += 1
        spec = responses[i]
        return {
            "ok": True,
            "parsed": spec,
            "raw": "{}",
            "in_tokens": 10,
            "out_tokens": 10,
            "latency_ms": 5,
        }

    _fake.calls = calls
    return _fake


# ── (2) I1: 2-project / zero-contract spec is ACCEPTED, not rejected ─────


def test_two_project_zero_contracts_degrades_not_rejects(monkeypatch):
    """The prod incident shape. First attempt = 2 projects / 0 contracts
    (trips the validator). The corrective retry STILL emits 0 contracts
    (Sonnet-5 can't enumerate them). On the FINAL attempt spec_gen must
    DEGRADE — accept ok=True with contracts_degraded=True and a logged
    warning — NOT reject. I1 honored: the customer never gets nothing."""
    import v2.brain as brain

    rec = _RecordingLogger()
    _install_common_stubs(monkeypatch, rec_logger=rec)
    # Both the primary call AND the correction retry ship zero contracts.
    fake = _make_fake_llm([
        dict(_TWO_PROJECT_NO_CONTRACTS),
        dict(_TWO_PROJECT_NO_CONTRACTS),
    ])
    monkeypatch.setattr(brain, "_llm_structured_call", fake, raising=False)

    result = sg.generate_spec(message="wire panel to v1API", projects=_PROJECTS)

    # I1: NOT rejected — the customer gets a real spec.
    assert result["ok"] is True, (
        f"I1 VIOLATED — spec rejected on missing-contracts-only: "
        f"{result.get('error')!r}"
    )
    assert result["parsed"].get("todos"), "degraded spec must keep its todos"
    # Durable, observable degrade flag on BOTH the result and the spec.
    assert result.get("contracts_degraded") is True
    assert result["parsed"].get("contracts_degraded") is True
    # Structured warning emitted (fast-path 2026-08-04 uses the *_fastpath
    # event name; either the fast-path or the post-re-prompt degrade is fine).
    events = [e for (e, _kw) in rec.warnings]
    assert any("spec_gen_degraded_no_contracts" in e for e in events), (
        f"degrade warning not logged; got {events!r}"
    )
    # 2026-08-04: when the SOLE error is missing-contracts, we degrade on the
    # FIRST validation and SKIP the futile, slow re-prompt (it near-never emits
    # grounded contracts and drove a 900s spec-gen timeout in prod). So the
    # correction retry must NOT run — exactly ONE LLM call.
    assert fake.calls["n"] == 1, "fast-path degrade must not re-prompt"


# ── (3) a DIFFERENT sole error still REJECTS ─────────────────────────────


def test_two_project_missing_intent_still_rejects(monkeypatch):
    """Guard tightness: if the sole error is NOT missing-contracts (here:
    a missing intent), spec_gen must still REJECT. We do not ship a
    genuinely broken spec under the degrade banner."""
    import v2.brain as brain

    rec = _RecordingLogger()
    _install_common_stubs(monkeypatch, rec_logger=rec)
    broken = dict(_TWO_PROJECT_NO_CONTRACTS)
    broken["intent"] = ""  # trips "intent missing or not a string" first
    fake = _make_fake_llm([dict(broken), dict(broken)])
    monkeypatch.setattr(brain, "_llm_structured_call", fake, raising=False)

    result = sg.generate_spec(message="broken", projects=_PROJECTS)

    assert result["ok"] is False, "a genuinely broken spec must still reject"
    assert "intent" in (result.get("error") or "").lower()
    # No degrade flag leaked onto a rejected spec.
    assert result.get("contracts_degraded") is not True
    events = [e for (e, _kw) in rec.warnings]
    assert "spec_gen_degraded_no_contracts" not in events


# ── (4) single-project / zero-contract spec is unaffected ────────────────


def test_single_project_zero_contracts_unaffected(monkeypatch):
    """A single-project spec has no cross-project boundary — the
    multi-project gate never fires, so it's accepted on the FIRST attempt
    with no degrade flag and no retry."""
    import v2.brain as brain

    rec = _RecordingLogger()
    _install_common_stubs(monkeypatch, rec_logger=rec)
    single = dict(_TWO_PROJECT_NO_CONTRACTS)
    single["projects"] = {"proj_v1api": {"role": "edit", "why": "b",
                                         "expected_change": "x"}}
    single["todos"] = [
        {"title": "t1", "description": "d1", "edit_project_ids": ["proj_v1api"]},
        {"title": "t2", "description": "d2", "edit_project_ids": ["proj_v1api"]},
    ]
    fake = _make_fake_llm([dict(single)])
    monkeypatch.setattr(brain, "_llm_structured_call", fake, raising=False)

    result = sg.generate_spec(message="single project work", projects=_PROJECTS)

    assert result["ok"] is True
    assert result.get("contracts_degraded") is not True
    assert result["parsed"].get("contracts_degraded") is not True
    # Accepted on the FIRST call — no correction retry needed.
    assert fake.calls["n"] == 1
    events = [e for (e, _kw) in rec.warnings]
    assert "spec_gen_degraded_no_contracts" not in events


# ── (5) missing-contracts fast-path degrades on the FIRST attempt ────────


def test_missing_contracts_degrades_without_nudge(monkeypatch):
    """2026-08-04 (prod session clar_785e0b3): when the SOLE validation error
    is `multi_project_requires_contracts`, spec-gen degrades IMMEDIATELY and
    does NOT re-prompt. The old nudge-once path let a slow sonnet-5 re-prompt
    eat the 900s wall-clock BEFORE the degrade could run → total timeout. The
    re-prompt is near-useless here anyway (the model emits UNGROUNDED contracts
    without the sibling's real routes — the ticket-404 source); enforcement
    moves to the finalize cross-project net (grounded against producer_routes_
    for). So even a retry that WOULD carry contracts is never reached."""
    import v2.brain as brain

    rec = _RecordingLogger()
    _install_common_stubs(monkeypatch, rec_logger=rec)
    fixed = dict(_TWO_PROJECT_NO_CONTRACTS)
    fixed["contracts"] = [{
        "id": "create_thing",
        "transport": "http",
        "endpoint": {"method": "POST", "path": "/v1/things"},
        "producer": {"project_id": "proj_v1api", "todo_idx": 0},
        "consumers": [{"project_id": "proj_panel", "todo_idx": 1}],
    }]
    fake = _make_fake_llm([
        dict(_TWO_PROJECT_NO_CONTRACTS),  # attempt 1: no contracts → fast degrade
        dict(fixed),                      # would-be retry: NEVER consumed
    ])
    monkeypatch.setattr(brain, "_llm_structured_call", fake, raising=False)

    result = sg.generate_spec(message="wire panel to v1API", projects=_PROJECTS)

    assert result["ok"] is True                          # I1: customer gets a spec
    assert result.get("contracts_degraded") is True      # degraded, not nudged
    # The retry (with contracts) was NOT reached — exactly one call.
    assert fake.calls["n"] == 1, "fast-path must skip the re-prompt"
    events = [e for (e, _kw) in rec.warnings]
    assert any("spec_gen_degraded_no_contracts" in e for e in events)
