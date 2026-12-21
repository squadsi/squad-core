"""Bug-diagnosis pass (2026-07-09) — symptom-anchored static localization.

Locks the behaviour built for the coupon incident (session 8a50d8f7):
SquadCode had ONE pipeline (discover → scope → spec → build) with no debug
loop, so a single-field-mismatch backend BUG got over-scoped into a Panel
rebuild. The diagnosis pass anchors on the failure signal the customer
gave, traces it to the divergence point, and emits a localized root_cause
that biases spec_gen to the MINIMAL fix.

The tests assert the FULL contract:
  • the coupon-class case — "No Details" + endpoint + a write-field-A /
    read-field-B code fixture → the loop localizes to the READ site and
    emits a root_cause pointing there; spec_gen is then framed to fix
    minimally at that location (not re-scope);
  • a bug with NO extractable signal → no root_cause → normal flow;
  • a non-bug (feature) → completely unaffected;
  • the confidence gate; never-raises; end-to-end threading
    (message → scope=bug → diagnosis → root_cause on session → spec_gen
    prompt carries it).
"""
from __future__ import annotations

import asyncio
import json

import pytest

from v2.agents.diagnosis import (
    FailureSignal,
    RootCause,
    build_root_cause_hint,
    diagnose,
    extract_signal,
    reproduce,
    root_cause_gate_open,
)
from v2.agents.diagnosis.agent import DiagnosisAgent
from v2.agents.diagnosis.signal import (
    enrich_signal_llm,
    extract_signal_deterministic,
)

# ── 1. Failure-signal extraction (deterministic) ──────────────────────

def test_deterministic_signal_the_coupon_case():
    """The reference incident: `"No Details"` + POST endpoint + payload
    are all recovered by the deterministic layer alone — no LLM needed to
    anchor."""
    msg = (
        'The coupon MC26 is broken. When I do POST /v1/coupon/MC26 the '
        'response is "No Details" and the status is 400. '
        'payload {"code":"MC26","cart":123}'
    )
    sig = extract_signal_deterministic(msg)
    assert sig.http_method == "POST"
    assert sig.endpoint == "/v1/coupon/MC26"
    assert sig.error_message == "No Details"
    assert sig.http_status == "400"
    assert '"code":"MC26"' in sig.payload
    assert sig.is_actionable()
    assert sig.source == "deterministic"


def test_deterministic_signal_status_cue_required():
    """A bare 3-digit number without a status/http/error cue is NOT read
    as an HTTP status (guards against 'I have 200 users')."""
    assert extract_signal_deterministic("I have 200 users").http_status == ""
    assert extract_signal_deterministic("error 503 from gateway").http_status == "503"
    assert extract_signal_deterministic("returned 404").http_status == "404"


def test_deterministic_signal_expected_vs_actual():
    sig = extract_signal_deterministic(
        "the discount should be 20 but got 0 instead"
    )
    assert sig.expected == "20"
    assert "0" in sig.actual
    assert sig.is_actionable()


def test_deterministic_signal_stack_frames():
    sig = extract_signal_deterministic(
        "crash:\n  at CouponService.Apply (APIService.cs:2892)\n"
        "  at Controller.Post (CouponController.cs:41)"
    )
    assert len(sig.stack_frames) == 2
    assert "APIService.cs:2892" in sig.stack_frames[0]
    assert sig.is_actionable()


def test_deterministic_signal_empty_and_vague():
    assert not extract_signal_deterministic("").is_actionable()
    assert not extract_signal_deterministic("   ").is_actionable()
    # A vague "it's broken" has no anchor → not actionable.
    assert not extract_signal_deterministic("the thing is broken").is_actionable()


def test_deterministic_signal_never_raises_on_junk():
    # Weird unicode / control chars must not blow up the regexes.
    for junk in ("\x00\x01", "]]]{{{", "🐞" * 100, "/" * 500):
        s = extract_signal_deterministic(junk)
        assert isinstance(s, FailureSignal)


# ── 2. Signal LLM enrichment (light, best-effort) ─────────────────────

def test_enrich_fills_only_empty_fields():
    """The LLM enrichment fills gaps but never overwrites what the
    (more reliable) regex layer already found."""
    base = FailureSignal(endpoint="/x", error_message="", source="deterministic")

    def fake_llm(prompt, tenant_id):
        return json.dumps({
            "error_message": "Null reference",
            "endpoint": "/WRONG",  # must NOT override the regex value
            "expected": "a coupon",
            "actual": "nothing",
        })

    out = enrich_signal_llm("msg", base, llm_call=fake_llm)
    assert out.error_message == "Null reference"  # filled (was empty)
    assert out.endpoint == "/x"                   # regex value preserved
    assert out.expected == "a coupon"
    assert out.source == "deterministic+llm"


def test_enrich_degrades_to_base_on_llm_failure():
    base = FailureSignal(endpoint="/x", source="deterministic")

    def boom(prompt, tenant_id):
        raise RuntimeError("llm down")

    out = enrich_signal_llm("msg", base, llm_call=boom)
    assert out is base  # unchanged — never raises


def test_enrich_ignores_non_json():
    base = FailureSignal(endpoint="/x")
    out = enrich_signal_llm("msg", base, llm_call=lambda p, t: "not json at all")
    assert out.endpoint == "/x"


# ── 3. RootCause parsing + confidence ─────────────────────────────────

def test_root_cause_from_dict_requires_file():
    assert RootCause.from_dict({"divergence": "x", "confidence": 0.9}) is None
    assert RootCause.from_dict({}) is None
    assert RootCause.from_dict(None) is None
    assert RootCause.from_dict("garbage") is None


def test_root_cause_from_dict_clamps_and_parses():
    rc = RootCause.from_dict({
        "file": "APIService.cs", "line": "2892", "symbol": "applyCoupon",
        "divergence": "reads coupon.reason but type is in coupon.category",
        "minimal_fix_target": "read coupon.category",
        "confidence": 1.7,  # clamp to 1.0
    })
    assert rc is not None
    assert rc.file == "APIService.cs"
    assert rc.line == 2892
    assert rc.confidence == 1.0
    assert rc.source == "static"


def test_root_cause_confidence_gate():
    rc = RootCause(file="a.cs", confidence=0.8)
    assert rc.is_confident(0.6)
    assert not rc.is_confident(0.9)
    # No file → never confident.
    assert not RootCause(file="", confidence=1.0).is_confident(0.0)


# ── 4. The gate: only confident scope=bug opens diagnosis ─────────────

def test_root_cause_gate_open():
    assert root_cause_gate_open(
        {"discovery_scope_class": "bug", "discovery_scope_confidence": 0.75})
    # low confidence bug → closed
    assert not root_cause_gate_open(
        {"discovery_scope_class": "bug", "discovery_scope_confidence": 0.2})
    # non-bug scopes → closed
    for sc in ("feature", "task", "unknown", "question", ""):
        assert not root_cause_gate_open(
            {"discovery_scope_class": sc, "discovery_scope_confidence": 0.99})
    # absent / junk → closed, never raises
    assert not root_cause_gate_open(None)
    assert not root_cause_gate_open({})


# ── 5. spec_gen consumption: the root_cause hint ──────────────────────

def test_root_cause_hint_frames_minimal_fix_at_location():
    """A confident localized root_cause → the hint names the location, the
    divergence, and the minimal fix, and forbids re-scoping."""
    disc = {"discovery_root_cause": {
        "file": "src/APIService.cs", "line": 2892, "symbol": "applyCoupon",
        "divergence": "reads coupon.reason but the type is stored in coupon.category",
        "minimal_fix_target": "read coupon.category instead of coupon.reason",
        "confidence": 0.85, "project_id": "proj_api",
    }}
    hint = build_root_cause_hint(disc)
    assert "ROOT CAUSE" in hint
    assert "src/APIService.cs:2892" in hint
    assert "applyCoupon" in hint
    assert "coupon.category" in hint
    assert "proj_api" in hint
    # It must forbid re-investigation / broadening.
    assert "Do NOT re-investigate" in hint
    # It must preserve the genuine cross-project safety (Hard Rule 7b).
    assert "Hard Rule 7b" in hint


def test_root_cause_hint_empty_when_no_cause_or_low_confidence():
    # No root_cause at all → empty (prompt unchanged).
    assert build_root_cause_hint({}) == ""
    assert build_root_cause_hint(None) == ""
    assert build_root_cause_hint("garbage") == ""
    # A root_cause without a file → empty.
    assert build_root_cause_hint(
        {"discovery_root_cause": {"divergence": "x", "confidence": 0.9}}) == ""
    # Below the confidence floor → empty.
    assert build_root_cause_hint(
        {"discovery_root_cause": {"file": "a.cs", "confidence": 0.1}}) == ""


def _cause(source):
    return {"discovery_root_cause": {
        "file": "src/APIService.cs", "line": 2892, "symbol": "applyCoupon",
        "divergence": "reads coupon.reason but stored in coupon.category",
        "confidence": 0.85, "project_id": "proj_api", "source": source}}


def test_hint_static_source_is_todays_confident_block():
    # reproduce off / not run → byte-for-byte today's block (no confirm banner)
    h = build_root_cause_hint(_cause("static"))
    assert "Do NOT re-investigate" in h and "REPRODUCED" not in h


def test_hint_reproduced_source_strengthens():
    # S2: a CONFIRMED cause earns the strong 'fix minimally HERE' + a banner
    h = build_root_cause_hint(_cause("reproduced"))
    assert "REPRODUCED" in h and "CONFIRMED" in h
    assert "Do NOT re-investigate" in h        # still the confident directive


def test_hint_not_reproduced_source_softens_to_a_lead():
    # S2: an UNCONFIRMED cause is a LEAD — never the 'do not broaden' mandate
    h = build_root_cause_hint(_cause("not_reproduced"))
    assert "LEAD" in h and "WIDEN" in h
    assert "Do NOT re-investigate" not in h    # the mandate is withheld
    assert "Hard Rule 7b" in h                 # cross-project safety preserved


def test_spec_generator_wrapper_delegates_to_diagnosis():
    """spec_generator._build_root_cause_hint is a thin wrapper over the
    diagnosis module's pure function — same output, never raises."""
    from v2.agents.spec_generator import _build_root_cause_hint as sg_hint
    disc = {"discovery_root_cause": {
        "file": "a.cs", "line": 5, "divergence": "wrong field",
        "confidence": 0.8,
    }}
    assert sg_hint(disc) == build_root_cause_hint(disc)
    assert "a.cs:5" in sg_hint(disc)
    assert sg_hint({}) == ""
    assert sg_hint(None) == ""


# ── 6. The localization loop — the coupon class ───────────────────────
# A code fixture where a value is WRITTEN to field A but READ from field B.
# The loop must localize to the READ site and emit a root_cause there.

_COUPON_WRITE_SITE = (
    "0001 | public void CreateBundleCoupon(Coupon c) {\n"
    "0002 |     c.category = DiscountCategory.BundleOffer;  // WRITE to category\n"
    "0003 | }\n"
)
_COUPON_READ_SITE = (
    "2890 | public Result applyCoupon(Coupon coupon) {\n"
    "2891 |     // divergence: type is stored in `category`, not `reason`\n"
    "2892 |     if (coupon.reason == CouponReason.BundleOffer) {  // READ wrong field\n"
    "2893 |         return Ok(coupon.details);\n"
    "2894 |     }\n"
    '2895 |     return Error("No Details");  // the reported symptom\n'
    "2896 | }\n"
)


class _FakeToolCall:
    """Mimics a litellm tool_call object: .id, .function.name, .arguments."""
    def __init__(self, call_id, name, args):
        self.id = call_id
        self.function = type("F", (), {"name": name, "arguments": json.dumps(args)})()


class _FakeMessage:
    def __init__(self, tool_calls=None, content=""):
        self.tool_calls = tool_calls or []
        self.content = content

    def model_dump(self):
        return {"role": "assistant", "content": self.content}


class _FakeChoice:
    def __init__(self, message):
        self.message = message
        self.finish_reason = "stop"


class _FakeResp:
    def __init__(self, message):
        self.choices = [_FakeChoice(message)]


def _install_fake_llm_and_tools(monkeypatch, script):
    """Patch the DiagnosisAgent's LLM + tool-build seams so the loop runs
    with a scripted model and an in-memory 'codebase' (no DB, no network).

    `script` is a list of _FakeMessage — one per round.
    """
    import v2.agents.discovery.agent as disc_agent_mod

    # 1) Model resolution + token helpers → no-op / cheap.
    monkeypatch.setattr(
        "claude_runner._get_litellm_model", lambda t="analysis": ("fake/model", "fake"),
        raising=False,
    )
    monkeypatch.setattr(
        "claude_runner._safe_temperature", lambda m, t: t, raising=False,
    )
    monkeypatch.setattr(
        "contracts.model_limits.model_out_limit", lambda m: 4096, raising=False,
    )

    # 2) Cost scope + charge → no-ops.
    import cost.context as _cc
    import cost.explicit_charge as _ce

    class _NullScope:
        def __enter__(self): return self
        def __exit__(self, *a): return False

    monkeypatch.setattr(_cc, "scope", lambda **kw: _NullScope(), raising=False)
    monkeypatch.setattr(_ce, "mark_skip_hook_charge", lambda k: None, raising=False)
    monkeypatch.setattr(_ce, "charge_completion", lambda **kw: None, raising=False)

    # 3) litellm.acompletion → returns the next scripted message.
    import litellm
    it = iter(script)

    async def _fake_acompletion(**kwargs):
        return _FakeResp(next(it))

    monkeypatch.setattr(litellm, "acompletion", _fake_acompletion, raising=False)

    # 4) Tool build → a fake read tool the gateway can dispatch. We stub
    #    DiscoveryAgent._build_tools so no repo clone / atlas is needed;
    #    the fake 'read_file' returns our in-memory fixture.
    class _FakeTool:
        name = "read_file"
        description = "read a file"
        args_schema = None

        def invoke(self, args):
            path = str(args.get("file_path") or "")
            if "APIService" in path or "coupon" in path.lower():
                return _COUPON_READ_SITE
            return _COUPON_WRITE_SITE

    def _fake_build_tools(self, build_local_tools):
        self._project_tools = {"proj_api": {"read_file": _FakeTool()}}
        return [_FakeTool()]

    monkeypatch.setattr(
        disc_agent_mod.DiscoveryAgent, "_build_tools", _fake_build_tools,
        raising=True,
    )


@pytest.mark.asyncio
async def test_localization_loop_finds_the_read_site(monkeypatch):
    """The full loop: given the coupon signal + the write/read fixture,
    the scripted model reads the applyCoupon site, sees the wrong-field
    read, and submits a root_cause pointing THERE."""
    signal = FailureSignal(
        error_message="No Details", endpoint="/v1/coupon/MC26",
        http_method="POST", http_status="400", source="deterministic",
    )
    script = [
        # Round 1: read the handler.
        _FakeMessage(tool_calls=[
            _FakeToolCall("t1", "read_file",
                          {"file_path": "src/APIService.cs", "project_id": "proj_api"}),
        ]),
        # Round 2: localized → submit root_cause at the READ site (2892).
        _FakeMessage(tool_calls=[
            _FakeToolCall("t2", "submit_root_cause", {
                "file": "src/APIService.cs", "line": 2892,
                "symbol": "applyCoupon", "project_id": "proj_api",
                "divergence": "reads coupon.reason but the type is written to "
                              "coupon.category (write-field vs read-field mismatch)",
                "minimal_fix_target": "read coupon.category instead of coupon.reason",
                "confidence": 0.85,
                "evidence": ["src/APIService.cs:2892"],
            }),
        ]),
    ]
    _install_fake_llm_and_tools(monkeypatch, script)

    agent = DiagnosisAgent(
        signal=signal, message="coupon MC26 broken",
        projects=[{"id": "proj_api", "name": "v1API", "repos": {"v1API": "o/r"},
                   "tenant_id": "t1", "workspace_id": "w1"}],
    )
    rc = await agent.diagnose()
    assert rc is not None
    assert rc.file == "src/APIService.cs"
    assert rc.line == 2892                       # the READ site, not the write
    assert rc.symbol == "applyCoupon"
    assert "coupon.category" in rc.divergence
    assert rc.confidence == 0.85
    assert rc.source == "static"                 # v1 = static, not reproduced


@pytest.mark.asyncio
async def test_localization_loop_walks_away_when_model_cannot_localize(monkeypatch):
    """If the model never submits (says UNLOCALIZED), the loop returns
    None → no root_cause → the pipeline is unaffected."""
    signal = FailureSignal(error_message="No Details", endpoint="/x",
                           source="deterministic")
    script = [_FakeMessage(tool_calls=[], content="UNLOCALIZED")]
    _install_fake_llm_and_tools(monkeypatch, script)
    agent = DiagnosisAgent(
        signal=signal, message="broken",
        projects=[{"id": "proj_api", "name": "v1API", "repos": {"v1API": "o/r"},
                   "tenant_id": "t1", "workspace_id": "w1"}],
    )
    assert await agent.diagnose() is None


@pytest.mark.asyncio
async def test_localization_loop_never_raises(monkeypatch):
    """A blowing-up LLM must degrade to None, never propagate."""
    signal = FailureSignal(error_message="x", endpoint="/x")
    import litellm

    async def _boom(**kwargs):
        raise RuntimeError("provider down")

    monkeypatch.setattr(
        "claude_runner._get_litellm_model", lambda t="analysis": ("m", "p"),
        raising=False)
    monkeypatch.setattr(
        "claude_runner._safe_temperature", lambda m, t: t, raising=False)
    monkeypatch.setattr(
        "contracts.model_limits.model_out_limit", lambda m: 4096, raising=False)
    import v2.agents.discovery.agent as disc_agent_mod
    monkeypatch.setattr(
        disc_agent_mod.DiscoveryAgent, "_build_tools",
        lambda self, b: [], raising=True)
    monkeypatch.setattr(litellm, "acompletion", _boom, raising=False)
    agent = DiagnosisAgent(
        signal=signal, message="x",
        projects=[{"id": "p", "name": "P", "repos": {}, "tenant_id": "t",
                   "workspace_id": "w"}],
    )
    assert await agent.diagnose() is None


# ── 7. Top-level diagnose() — gate + no-signal + confidence ───────────

@pytest.mark.asyncio
async def test_diagnose_skips_non_bug():
    """Feature scope → gate closed → returns None WITHOUT running the loop
    (a feature is completely unaffected)."""
    rc = await diagnose(
        message="add a coupons center", projects=[{"id": "p"}],
        session_data={"discovery_scope_class": "feature",
                      "discovery_scope_confidence": 0.99},
    )
    assert rc is None


@pytest.mark.asyncio
async def test_diagnose_skips_when_no_actionable_signal(monkeypatch):
    """A bug with NO extractable signal → no root_cause → normal flow.
    The loop must NOT even be constructed."""
    called = {"loop": False}

    async def _spy(self):
        called["loop"] = True
        return None

    monkeypatch.setattr(DiagnosisAgent, "diagnose", _spy, raising=True)
    rc = await diagnose(
        message="something is broken, please fix it",  # no signal anchor
        projects=[{"id": "p"}],
        session_data={"discovery_scope_class": "bug",
                      "discovery_scope_confidence": 0.8},
        enrich_with_llm=False,
    )
    assert rc is None
    assert called["loop"] is False  # loop never ran — no anchor


@pytest.mark.asyncio
async def test_diagnose_discards_low_confidence_root_cause(monkeypatch):
    """A localized-but-uncertain cause (below the root-cause floor) is
    discarded → no bias downstream."""
    async def _low(self):
        return RootCause(file="a.cs", line=1, confidence=0.3)

    monkeypatch.setattr(DiagnosisAgent, "diagnose", _low, raising=True)
    rc = await diagnose(
        message='POST /x returned "boom" status 500',
        projects=[{"id": "p"}],
        session_data={"discovery_scope_class": "bug",
                      "discovery_scope_confidence": 0.8},
        enrich_with_llm=False,
    )
    assert rc is None


@pytest.mark.asyncio
async def test_diagnose_returns_confident_cause(monkeypatch):
    async def _good(self):
        return RootCause(file="a.cs", line=42, divergence="wrong field",
                         confidence=0.9)

    monkeypatch.setattr(DiagnosisAgent, "diagnose", _good, raising=True)
    rc = await diagnose(
        message='POST /x returned "boom" status 500',
        projects=[{"id": "p"}],
        session_data={"discovery_scope_class": "bug",
                      "discovery_scope_confidence": 0.8},
        enrich_with_llm=False,
    )
    assert rc is not None
    assert rc.file == "a.cs" and rc.line == 42


@pytest.mark.asyncio
async def test_diagnose_never_raises(monkeypatch):
    async def _boom(self):
        raise RuntimeError("loop exploded")

    monkeypatch.setattr(DiagnosisAgent, "diagnose", _boom, raising=True)
    rc = await diagnose(
        message='POST /x returned "boom" status 500',
        projects=[{"id": "p"}],
        session_data={"discovery_scope_class": "bug",
                      "discovery_scope_confidence": 0.8},
        enrich_with_llm=False,
    )
    assert rc is None


# ── 8. v1 extension point: reproduce() is a no-op stub ────────────────

def test_reproduce_is_static_noop_in_v1():
    """v1 is STATIC — reproduce() never executes anything, returns None,
    and the root_cause stays source='static'. This is the single seam a
    later 'actually run it' layer replaces."""
    sig = FailureSignal(endpoint="/x", error_message="boom")
    rc = RootCause(file="a.cs", confidence=0.9, source="static")
    assert reproduce(sig, rc) is None
    assert rc.source == "static"


# ── 9. End-to-end threading through the orchestrator hook ─────────────

@pytest.mark.asyncio
async def test_orchestrator_hook_threads_root_cause_to_session(monkeypatch):
    """The full thread: scope=bug on session.data → orchestrator's
    _run_bug_diagnosis calls diagnose(), persists `discovery_root_cause`
    onto session.data → it rides the `discovery_*` channel into
    _disc_for_gen → build_root_cause_hint frames the spec_gen prompt."""
    from v2.orchestration import spec_orchestrator as orch

    # Stub diagnose() to return a confident cause without running the loop.
    async def _fake_diagnose(**kwargs):
        assert kwargs["session_data"]["discovery_scope_class"] == "bug"
        return RootCause(
            file="src/APIService.cs", line=2892, symbol="applyCoupon",
            divergence="reads coupon.reason but type is in coupon.category",
            minimal_fix_target="read coupon.category", confidence=0.85,
            project_id="proj_api", source="static",
        )

    import v2.agents.diagnosis as diag_mod
    monkeypatch.setattr(diag_mod, "diagnose", _fake_diagnose, raising=True)

    # Capture session_manager.update writes.
    writes: dict = {}
    monkeypatch.setattr(
        orch.session_manager, "update",
        lambda sid, **kw: writes.update(kw.get("data") or {}), raising=False)

    # Build a minimal orchestrator instance without running __init__.
    inst = orch.SpecOrchestrator.__new__(orch.SpecOrchestrator)
    session = {"data": {"discovery_scope_class": "bug",
                        "discovery_scope_confidence": 0.8}}
    await inst._run_bug_diagnosis(
        sid="sid_abc123", text='POST /v1/coupon/MC26 returned "No Details" 400',
        session=session,
        proj_list=[{"id": "proj_api", "name": "v1API", "repos": {},
                    "tenant_id": "t1", "workspace_id": "w1"}],
        tenant_id="t1", github_token="",
        discovery_summary="coupon apply investigated",
    )

    # Persisted to the DB channel + mirrored onto the local session dict.
    assert writes["discovery_root_cause"]["file"] == "src/APIService.cs"
    assert writes["discovery_root_cause_source"] == "static"
    assert session["data"]["discovery_root_cause"]["line"] == 2892

    # The spec_gen dict is built by copying discovery_* keys → carries it.
    _disc_for_gen = {
        k: v for k, v in session["data"].items() if k.startswith("discovery_")
    }
    assert "discovery_root_cause" in _disc_for_gen
    hint = build_root_cause_hint(_disc_for_gen)
    assert "src/APIService.cs:2892" in hint
    assert "coupon.category" in hint
    assert "Do NOT re-investigate" in hint


@pytest.mark.asyncio
async def test_orchestrator_hook_noop_for_non_bug(monkeypatch):
    """A feature session → the hook writes NOTHING (byte-for-byte today)."""
    from v2.orchestration import spec_orchestrator as orch

    writes: dict = {}
    monkeypatch.setattr(
        orch.session_manager, "update",
        lambda sid, **kw: writes.update(kw.get("data") or {}), raising=False)

    inst = orch.SpecOrchestrator.__new__(orch.SpecOrchestrator)
    session = {"data": {"discovery_scope_class": "feature",
                        "discovery_scope_confidence": 0.99}}
    await inst._run_bug_diagnosis(
        sid="sid_feat", text="add a coupons center", session=session,
        proj_list=[{"id": "p"}], tenant_id="t", github_token="",
        discovery_summary="",
    )
    assert writes == {}                       # nothing persisted
    assert "discovery_root_cause" not in session["data"]


@pytest.mark.asyncio
async def test_orchestrator_hook_never_raises(monkeypatch):
    """A blowing-up diagnose() must never break the pipeline."""
    import v2.agents.diagnosis as diag_mod
    from v2.orchestration import spec_orchestrator as orch

    async def _boom(**kwargs):
        raise RuntimeError("diagnosis exploded")

    monkeypatch.setattr(diag_mod, "diagnose", _boom, raising=True)
    monkeypatch.setattr(
        orch.session_manager, "update", lambda sid, **kw: None, raising=False)

    inst = orch.SpecOrchestrator.__new__(orch.SpecOrchestrator)
    session = {"data": {"discovery_scope_class": "bug",
                        "discovery_scope_confidence": 0.8}}
    # Must not raise.
    await inst._run_bug_diagnosis(
        sid="sid_x", text='POST /x "boom" 500', session=session,
        proj_list=[{"id": "p"}], tenant_id="t", github_token="",
        discovery_summary="",
    )
