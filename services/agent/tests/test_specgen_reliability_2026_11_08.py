"""Deploy 4 (2026-11-08) — spec generation reliability + honest failures.

Forensic ~/projects/sq-tools/out/forensic-specgen-2026-11-08.md, prod session
clar_224fce25b7de9a2b (Acme funnel-builder rebuild): Sonnet's spec had a DAG
cycle -> the corrective re-prompt dropped the submit_spec tool -> the model wrote the
tool call as TEXT -> unparseable -> Kimi/Moonshot account suspended -> Sonnet 4.6's
spec had a role=edit project with no todo -> reject -> the customer was asked to
"specify which project". All synthetic; no network, no DB.
"""
from __future__ import annotations

import asyncio
import copy
import json

import pytest

import v2.agents.spec_generator as sg
from v2.agents import spec_recovery as sr
from v2.orchestration import honest_internal_fail as hif
from v2.orchestration import spec_gen_reject as sgr

MOONSHOT_ERR = (
    "litellm.RateLimitError: RateLimitError: OpenAIException - Your account "
    "org-2345b6c5cec541dd8fb42143964db6eb <ak-famkghb3> is suspended, please check your "
    "plan and billing details")

_PROJECTS = [{"id": "proj_main", "name": "Acme Main App"},
             {"id": "proj_backend", "name": "Acme Backend V1"}]


def _spec(cycle=True, orphan=True):
    s = {
        "intent": "rebuild the funnel builder editor",
        "scope_hint": "sprint",
        "projects": {"proj_main": {"role": "edit", "why": "editor UI", "expected_change": "x"}},
        "todos": [
            {"title": "funnel graph model", "description": "rebuild the funnel graph data model in the editor",
             "edit_project_ids": ["proj_main"]},
            {"title": "funnel editor canvas", "description": "rebuild the editor canvas on the new model",
             "edit_project_ids": ["proj_main"]},
        ],
        "acceptance_criteria": ["the editor builds a funnel in one pass"],
        "confidence": 0.9, "reasoning": "one feature", "contracts": [],
        "dag": [{"prerequisite": 0, "dependent": 1}],
    }
    if cycle:
        s["dag"].append({"prerequisite": 1, "dependent": 0})
    if orphan:
        s["projects"]["proj_backend"] = {"role": "edit", "why": "maybe api", "expected_change": "y"}
    return s


def _textual(spec: dict) -> str:
    parts = "".join(
        f'<parameter name="{k}">{v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)}</parameter>'
        for k, v in spec.items())
    return f'<invoke name="submit_spec">{parts}</invoke>'


class _Rec:
    def __init__(self):
        self.warnings, self.infos = [], []

    def warning(self, e, **kw):
        self.warnings.append((e, kw))

    def info(self, e, **kw):
        self.infos.append((e, kw))

    def error(self, *a, **kw):
        pass

    def debug(self, *a, **kw):
        pass


@pytest.fixture
def harness(monkeypatch):
    import claude_runner
    import cost.meter as meter
    import v2.brain as brain
    monkeypatch.setattr(claude_runner, "_get_litellm_model", lambda *_a, **_k: ("m", "p"), raising=False)
    monkeypatch.setattr(claude_runner, "model_out_limit", lambda *_a, **_k: 8000, raising=False)
    logged = []
    monkeypatch.setattr(brain, "_log_llm_result", lambda r, **k: logged.append(copy.deepcopy(r)), raising=False)
    charges = []
    monkeypatch.setattr(meter, "charge", lambda **kw: charges.append(kw) or 0)
    calls = []

    def install(responses):
        def _fake(**kw):
            calls.append(kw)
            r = responses[min(len(calls) - 1, len(responses) - 1)]
            return {"ok": bool(r.get("parsed")), "parsed": copy.deepcopy(r.get("parsed") or {}),
                    "raw": r.get("raw", "{}"), "in_tokens": 10, "out_tokens": 10, "latency_ms": 5,
                    "model": r.get("model", "sonnet-5-5"), "provider": "bedrock_anthropic_classic",
                    "tried": r.get("tried", ["sonnet-5-5@bedrock_anthropic_classic"]),
                    "task_type": "spec_generation", "error": ""}
        monkeypatch.setattr(brain, "_llm_structured_call", _fake, raising=False)
    return {"install": install, "calls": calls, "charges": charges, "logged": logged}


# ── 1. specgen-retry-tool ──────────────────────────────────────────────────

def test_textual_invoke_is_parsed():
    args = sr.parse_textual_tool_call(_textual(_spec()))
    assert args["intent"] == "rebuild the funnel builder editor"
    assert isinstance(args["todos"], list) and len(args["todos"]) == 2
    assert args["confidence"] == 0.9


@pytest.mark.parametrize("raw", [
    json.dumps({"name": "submit_spec", "input": {"intent": "x", "todos": []}}),
    json.dumps({"type": "tool_use", "name": "submit_spec", "arguments": json.dumps({"intent": "x"})}),
    "Here it is: " + json.dumps({"function": {"name": "submit_spec", "arguments": {"intent": "x"}}}),
    json.dumps({"tool_calls": [{"function": {"name": "submit_spec", "arguments": "{\"intent\": \"x\"}"}}]}),
])
def test_textual_json_tool_shapes(raw):
    assert sr.parse_textual_tool_call(raw)["intent"] == "x"


def test_brain_attempt_captures_textual_tool_call(monkeypatch):
    """Every chain attempt: a submit_spec call written as text fills the capture dict, so
    the brain gate counts it as a success instead of walking the chain."""
    import litellm

    import v2.brain_attempt as ba

    class _Msg:
        tool_calls = []
        content = _textual(_spec())

    class _Ch:
        message, finish_reason = _Msg(), "stop"

    class _Resp:
        choices = [_Ch()]
        usage = None
    monkeypatch.setattr(litellm, "completion", lambda **kw: _Resp())
    import cost.explicit_charge as ec
    monkeypatch.setattr(ec, "charge_completion", lambda **kw: None)
    cap: dict = {}
    tools = [{"type": "function", "function": {"name": "submit_spec", "parameters": {}}}]
    out = ba.brain_one_attempt(
        model="m", provider="p", kwargs={"model": "m", "messages": []}, task_type="spec_generation",
        kind="", tools=tools, tool_call_capture=cap, parse_decision=lambda raw: {},
        extract_response=lambda r: r.choices[0].message.content, verbose=False)
    assert out.tool_captured is True and cap["intent"] == "rebuild the funnel builder editor"


def test_retry_passes_same_tool_and_accepts_textual_reply(harness):
    """The clar_224 path end-to-end: cycle (fixed deterministically, no LLM call) ->
    orphan project -> corrective re-prompt WITH the first call's submit_spec tool -> the
    model answers with a TEXTUAL submit_spec that still lists the orphan -> demoted ->
    a valid spec, never a customer reject."""
    harness["install"]([{"parsed": _spec()}, {"parsed": {}, "raw": _textual(_spec(cycle=False))}])
    r = sg.generate_spec(message="rebuild funnel builder", projects=_PROJECTS)
    assert r["ok"] is True, r.get("error")
    first, retry = harness["calls"]
    assert first.get("tools") and retry.get("tools") == first.get("tools")
    assert isinstance(retry.get("tool_call_capture"), dict)
    assert "submit_spec tool" in retry["user_prompt"]
    p = r["parsed"]
    assert p["projects"]["proj_backend"]["role"] == "reference"
    assert any("demoted" in n for n in p.get("spec_repairs", []))
    meta = [c["metadata"] for c in harness["charges"] if c.get("kind") == "misc"]
    assert meta and meta[-1]["outcome"] == "spec_recovered"
    assert meta[-1]["first_reason_key"] == "edit_project_without_todo"   # validator order: orphan first
    assert meta[-1]["repairs"] == ["orphan_demote", "reprompt"]


def test_unparseable_retry_falls_back_to_repairing_first_spec(harness):
    """Retry still unreadable -> the FIRST spec is repaired (orphan demoted, then the
    cycle that surfaces next is broken) instead of rejecting the customer."""
    harness["install"]([{"parsed": _spec()}, {"parsed": {}, "raw": "<invoke name=\"submit_spec\">trunc"}])
    r = sg.generate_spec(message="rebuild funnel builder", projects=_PROJECTS)
    assert r["ok"] is True, r.get("error")
    assert r["spec_recovery"]["how"] == "demoted"
    assert r["spec_recovery"]["repairs"] == ["orphan_demote", "cycle_break"]
    assert r["parsed"]["dag"] == [{"prerequisite": 0, "dependent": 1}]


# ── 2. specgen-orphan-demote ───────────────────────────────────────────────

def test_cycle_break_drops_back_edge_only():
    s = _spec(orphan=False)
    s["todos"] = [dict(t, project_ids=["proj_main"]) for t in s["todos"]]   # hardened shape
    edges = sr.cycle_back_edges(s)
    assert edges == [{"prerequisite": 1, "dependent": 0}]
    assert len(s["dag"]) == 2                     # pure: the validator's copy is untouched
    raw = _spec(orphan=False)
    assert sr.drop_edges(raw, edges) == [{"prerequisite": 1, "dependent": 0}]
    assert raw["dag"] == [{"prerequisite": 0, "dependent": 1}]
    assert "closed a dependency cycle" in raw["spec_repairs"][0]


def test_repairs_revalidate_a_fresh_copy_of_the_emitted_spec():
    """The validator hardens in place and is NOT idempotent on its own output (prod
    replay: a re-validated hardened spec lost a todo). Repairs must re-validate a fresh
    copy of the spec as emitted, never the hardened one."""
    def validate(s):
        if s.get("_hardened"):
            return False, "contract x: its producer todo (idx 0) was dropped"
        s["_hardened"] = True
        pr = s.get("projects") or {}
        if any(v.get("role") == "edit" for k, v in pr.items() if k == "proj_backend"):
            return False, ("spec_edit_project_without_todo: project(s) proj_backend are marked role=edit "
                           "(advertised …")
        return True, ""
    emitted = _spec(cycle=False)
    seen = copy.deepcopy(emitted)
    ok, reason = validate(seen)
    ok, reason, spec = sr.deterministic_repair(copy.deepcopy(emitted), seen, reason, validate,
                                               demote=True, actions=[])
    assert ok, reason
    assert spec["projects"]["proj_backend"]["role"] == "reference"


def test_cycle_only_spec_repaired_without_llm_call(harness):
    harness["install"]([{"parsed": _spec(orphan=False)}])
    r = sg.generate_spec(message="rebuild funnel builder", projects=_PROJECTS)
    assert r["ok"] is True and len(harness["calls"]) == 1
    assert r["spec_recovery"]["how"] == "repaired_first"


def test_contract_only_cycle_gets_one_extra_retry():
    """No explicit edge on the cycle -> no deterministic fix -> 2 corrective rounds."""
    calls = []

    def validate(s):
        return (False, "contracts + dag would create a cycle through todo indices [0, 1, 0]. Drop one")

    def llm(up, tools, cap):
        calls.append(up)
        return {"parsed": {"intent": "x", "todos": [{}, {}], "dag": []}, "raw": "{}"}
    res: dict = {}
    import cost.meter as meter
    orig = meter.charge
    meter.charge = lambda **kw: 0
    try:
        spec, rej = sr.recover_invalid_spec(
            parsed={"intent": "x", "todos": [{}, {}], "dag": []},
            reason="contracts + dag would create a cycle through todo indices [0, 1, 0].",
            result=res, user_prompt="P", validate=validate, llm_call=llm, parse_json=lambda r: {},
            only_missing_contracts=lambda r: False, tools=[{"x": 1}])
    finally:
        meter.charge = orig
    assert rej and len(calls) == 2
    assert all("CORRECTION REQUIRED" in c and "cycle" in c for c in calls)
    assert res["spec_reject"]["reason_key"] == "dag_cycle" and res["spec_reject"]["rounds"] == 2


def test_unrepairable_spec_rejects_with_telemetry(harness):
    bad = _spec(cycle=False, orphan=False)
    bad["intent"] = ""
    harness["install"]([{"parsed": bad, "tried": ["sonnet-5-5@bedrock_anthropic_classic"]},
                        {"parsed": bad, "tried": ["kimi-k2.7@moonshot_direct", "sonnet-4-6@bedrock"]}])
    r = sg.generate_spec(message="x", projects=_PROJECTS)
    assert r["ok"] is False and r["error"].startswith("spec schema invalid")
    rj = r["parsed"]["_reject"]
    assert set(rj) == {"origin", "reason_key", "first_reason_key", "repairs", "rounds", "tried"}
    assert rj["origin"] == "validator"
    assert rj["tried"] == ["sonnet-5-5@bedrock_anthropic_classic", "kimi-k2.7@moonshot_direct", "sonnet-4-6@bedrock"]
    meta = [c for c in harness["charges"] if c.get("kind") == "misc"][-1]
    assert meta["amount_cents"] == 0 and meta["stage"] == "spec_generation"
    assert set(meta["metadata"]) == {"stage", "outcome", "reason_key", "first_reason_key", "repairs", "how", "tried"}
    assert meta["metadata"]["outcome"] == "spec_rejected"
    assert harness["logged"][-1]["parsed"]["_reject"]["origin"] == "validator"


# ── 3. honest-internal-fail ────────────────────────────────────────────────

def _run_not_ok(result, *, lang="en", session_data=None, request="rebuild the funnel builder",
                names=None, translate=None, monkeypatch=None):
    sent, asked = [], []

    async def send(m):
        sent.append(m)

    async def clar(qs):
        asked.extend(qs)
        return True
    if translate is not None:
        import v2.language_layer as ll
        monkeypatch.setattr(ll, "translate_from_english", translate)
    from v2.orchestration.spec_orchestrator import _classify_spec_gen_error, _localize
    state = asyncio.run(sgr.handle_not_ok(
        result=result, session_data=session_data or {}, lang=lang, nontechnical=False, send=send,
        emit_clarification=clar, localize=_localize, classify=_classify_spec_gen_error,
        sid="clar_224fce25", spec_request=request, project_names=names or {}))
    return state, sent, asked


_REJ = {"ok": False, "error": "spec schema invalid: spec_edit_project_without_todo: project(s) "
                              "proj_backend are marked role=edit (advertised …",
        "spec_reject": {"origin": "validator", "reason_key": "edit_project_without_todo"}}


def test_internal_failure_gets_honest_card_not_project_question():
    state, sent, asked = _run_not_ok(dict(_REJ), session_data={"discovery_affected_project_ids": []})
    assert state == "failed" and not asked and len(sent) == 1
    assert sent[0] == hif.HONEST_EN
    low = sent[0].lower()
    assert "inside squad" in low and "which project" not in low
    for vendor in ("sonnet", "claude", "kimi", "moonshot", "bedrock", "anthropic", "validator", "submit_spec"):
        assert vendor not in low


def test_honest_card_rendered_once_in_request_language(monkeypatch):
    seen = []

    async def tr(text, lang):
        seen.append((text, lang))
        return {"ar": "⚠️ صار خطأ من طرفنا", "tr": "⚠️ Bizim tarafımızda bir sorun oldu",
                "de": "⚠️ Bei uns ist ein Fehler aufgetreten"}[lang]
    for lang in ("ar", "tr", "de"):
        seen.clear()
        _, sent, _ = _run_not_ok(dict(_REJ), lang=lang, translate=tr, monkeypatch=monkeypatch)
        assert seen == [(hif.HONEST_EN, lang)] and len(sent) == 1 and sent[0] != hif.HONEST_EN


def test_translation_failure_falls_back_to_english(monkeypatch):
    async def boom(text, lang):
        raise RuntimeError("down")
    _, sent, _ = _run_not_ok(dict(_REJ), lang="de", translate=boom, monkeypatch=monkeypatch)
    assert sent == [hif.HONEST_EN]


def test_project_question_only_when_really_ambiguous():
    sd = {"discovery_affected_project_ids": ["proj_main", "proj_backend"], "discovery_confidence": 0.4}
    names = {"proj_main": "Main App", "proj_backend": "Backend V1"}
    state, sent, asked = _run_not_ok(dict(_REJ), session_data=sd, names=names, request="improve the funnel")
    assert state == "cancelled" and not sent and len(asked) == 1
    assert "Main App" in asked[0] and "Backend V1" in asked[0]
    # the customer named a project -> not ambiguous -> honest card
    _, sent, asked = _run_not_ok(dict(_REJ), session_data=sd, names=names, request="improve the funnel in Main App")
    assert not asked and sent == [hif.HONEST_EN]
    # well-grounded discovery -> not ambiguous
    _, sent, asked = _run_not_ok(dict(_REJ), session_data={**sd, "discovery_confidence": 0.78}, names=names)
    assert not asked and sent == [hif.HONEST_EN]


def test_provider_busy_is_not_relabelled():
    _, sent, _ = _run_not_ok({"ok": False, "error": "RateLimitError: too many requests"})
    assert sent and sent[0] != hif.HONEST_EN


# ── 4. provider-account-dead ───────────────────────────────────────────────

@pytest.fixture
def store(monkeypatch):
    from flags import service
    from v2 import provider_account_dead as pad
    data: dict = {}
    monkeypatch.setattr(service, "get", lambda key, parse_json=False, **k: data.get(key))
    monkeypatch.setattr(service, "set_flag", lambda key, *, value, **k: (
        data.pop(key, None) if value is None else data.__setitem__(key, value)))
    claimed: set = set()
    monkeypatch.setattr(pad, "_claim_alert", lambda p, d: (p, d) not in claimed and not claimed.add((p, d)))
    pad._reset()
    yield data
    pad._reset()


def test_moonshot_suspended_is_account_dead():
    from v2 import provider_account_dead as pad
    assert pad.is_account_dead_error(MOONSHOT_ERR)
    assert pad.is_account_dead_error("Your account org-x <ak-y> is suspend")   # the 160-char cut in prod
    assert pad.is_account_dead_error("Error: insufficient balance")
    assert not pad.is_account_dead_error("RateLimitError: Rate limit reached, please try again in 20s")
    assert not pad.is_account_dead_error("ServiceUnavailable: engine overloaded")
    assert not pad.is_account_dead_error("Timeout")


def test_dead_state_persists_across_restart_and_clears(store):
    from v2 import chain_walker as cw
    from v2 import provider_account_dead as pad
    sent = []
    pad.mark_dead("moonshot_direct", stage="spec_generation", model="kimi", error=MOONSHOT_ERR)
    assert "provider_account_dead:moonshot_direct" in store
    cw._reset_dead_providers()          # = process restart (in-memory breaker gone)
    assert cw._provider_is_dead("moonshot_direct") is True
    assert cw._provider_is_dead("moonshot_direct", now=10 ** 10) is True   # no cooldown revival
    pad.clear("moonshot_direct")
    assert cw._provider_is_dead("moonshot_direct") is False
    assert not sent


def test_bedrock_never_persisted(store):
    from v2 import provider_account_dead as pad
    assert pad.mark_dead("bedrock_anthropic_classic", error="account is suspended") is False
    assert not any(k.startswith("provider_account_dead:") for k in store)


def test_owner_alert_once_per_day(store):
    from v2 import provider_account_dead as pad
    out = []
    rec = {"since": "2026-09-29", "stage": "spec_generation", "model": "kimi", "error": MOONSHOT_ERR}
    assert pad.maybe_alert("moonshot_direct", rec, send=out.append) is True
    assert pad.maybe_alert("moonshot_direct", rec, send=out.append) is False
    assert pad.maybe_alert("zhipu_direct", rec, send=out.append) is True
    assert len(out) == 2 and "moonshot_direct" in out[0] and "stays in the fallback lists" in out[0]


@pytest.mark.asyncio
async def test_walker_skips_dead_provider_after_restart_keeps_it_listed(store, monkeypatch):
    from unittest.mock import patch

    from v2 import chain_walker as cw
    from v2 import provider_account_dead as pad
    monkeypatch.setattr(pad, "maybe_alert", lambda *a, **k: False)
    chain = [("sonnet-5-5", "bedrock_anthropic_classic"), ("kimi", "moonshot_direct"), ("sonnet-4-6", "bedrock_x")]

    def _fb(cur, _s):
        for i, (m, _) in enumerate(chain):
            if m == cur and i + 1 < len(chain):
                return chain[i + 1]
        return ("", "")
    gate = cw.compose_gates(cw.gate_provider_error, cw.gate_low_confidence())
    called = []

    async def call(model, provider):
        called.append(model)
        if model == "kimi":
            return cw.CallAttempt(model=model, provider=provider, exception=Exception(MOONSHOT_ERR))
        if model == "sonnet-4-6":
            return cw.CallAttempt(model=model, provider=provider, content="ok " * 50, confidence=0.9)
        return cw.CallAttempt(model=model, provider=provider, content="weak", confidence=0.2)
    cw._reset_dead_providers()
    with patch.multiple("claude_runner", _get_litellm_model=lambda s: chain[0], _get_litellm_fallback=_fb):
        r1 = await cw.walk_chain("spec_generation", call_fn=call, gate_fn=gate, max_attempts=4)
        assert r1.ok and r1.providers == ["bedrock_anthropic_classic", "moonshot_direct", "bedrock_x"]
        cw._reset_dead_providers()      # restart
        called.clear()
        r2 = await cw.walk_chain("spec_generation", call_fn=call, gate_fn=gate, max_attempts=4)
    assert r2.ok and "kimi" not in called
    assert ("kimi", "moonshot_direct") in chain          # never removed from the list


def test_ops_alert_formatting_passthrough():
    from ops_notify import OpsEvent, _format
    assert _format(OpsEvent(event_type="provider_account_dead", reason="🚨 x")) == "🚨 x"
