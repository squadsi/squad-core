"""test_discovery_provider_fallback — 2026-10-20 prod incident.

DeepSeek ran out of balance: discovery on openai/deepseek-v4-pro got
'litellm.BadRequestError: OpenAIException - Insufficient Balance', classified
it as PERMANENT (no chain walk), returned an empty report, and the orchestrator
asked the customer the ungrounded "I understood your request but couldn't
pinpoint exactly where in the code..." question.

Locks:
  * the provider-error classifier (billing / auth / rate vs real errors);
  * discovery walks the model chain on Insufficient Balance (and trips the
    balance circuit-breaker), kill switch restores the old bail;
  * diagnosis agent + signal walk the chain the same way;
  * an all-provider-failure report never yields a clarification question —
    the customer gets the honest "temporary problem on our side" message and
    the session is closed failed-retryable with the request persisted.
"""
from __future__ import annotations

import pytest

from v2 import chain_walker
from v2.agents.discovery.models import DiscoveryReport
from v2.llm_provider_errors import (
    classify_provider_error,
    is_provider_failure,
    next_model_after_failure,
    provider_fallback_enabled,
    provider_outage_message,
    report_is_llm_failure,
)

DEEPSEEK = ("openai/deepseek-v4-pro", "deepseek_direct")
CHAIN = [
    DEEPSEEK,
    ("openai/glm-5.2", "zhipu_direct"),
    ("bedrock/claude-sonnet-4-6", "bedrock"),
]
BALANCE_ERR = "litellm.BadRequestError: OpenAIException - Insufficient Balance"


class BadRequestError(Exception):
    """Stand-in for litellm.BadRequestError (status 400)."""
    status_code = 400


class AuthenticationError(Exception):
    status_code = 401


class RateLimitError(Exception):
    status_code = 429


# Prod 'analysis' chain as of 2026-10-20 (stage_model_config, read-only):
# deepseek-v4-pro is listed at priority 1 AND 3.
PROD_DUP_CHAIN = [
    DEEPSEEK,
    ("bedrock/global.anthropic.claude-sonnet-5-5", "bedrock_anthropic_classic"),
    DEEPSEEK,
    ("openai/qwen.qwen3-coder-next", "bedrock_mantle_openweight"),
]


@pytest.fixture(autouse=True)
def _clean_breaker(monkeypatch):
    import v2.llm_provider_errors as lpe
    monkeypatch.setattr(lpe, "_load_chain", lambda stage: list(CHAIN))
    chain_walker._reset_dead_providers()
    yield
    chain_walker._reset_dead_providers()


def _fallback(model, stage="analysis"):
    names = [m for m, _ in CHAIN]
    if model in names:
        i = names.index(model)
        if i + 1 < len(CHAIN):
            return CHAIN[i + 1]
    return ("", "")


# ── classifier ───────────────────────────────────────────────────────


@pytest.mark.parametrize("err,kind", [
    (BadRequestError(BALANCE_ERR), "billing"),
    ("Error code: 429 - insufficient_quota: You exceeded your current quota", "billing"),
    ("Error code: 402 - Payment Required", "billing"),
    ("anthropic: Your credit balance is too low to access the API", "billing"),
    ("余额不足或无可用资源包,请充值", "billing"),
    (AuthenticationError("Incorrect API key provided"), "auth"),
    (Exception("PermissionDeniedError: Error code: 403"), "auth"),
    (RateLimitError("slow down"), "rate_limit"),
    ("Too Many Requests", "rate_limit"),
])
def test_classifier_flags_provider_errors(err, kind):
    assert classify_provider_error(err) == kind
    assert is_provider_failure(err)


@pytest.mark.parametrize("err", [
    BadRequestError("This model's maximum context length is 128000 tokens"),
    Exception("Invalid schema for function 'read_file'"),
    ValueError("unexpected keyword argument"),
    "",
    None,
])
def test_classifier_ignores_real_errors(err):
    assert classify_provider_error(err) is None


def test_classifier_status_code_only():
    class E(Exception):
        status_code = 402
    assert classify_provider_error(E("opaque")) == "billing"


def test_next_model_handles_duplicate_chain_entries():
    """Prod chain lists deepseek twice: after deepseek (billing) and sonnet
    (rate limit) fail, the walk must reach qwen — not ping-pong back."""
    tried = {PROD_DUP_CHAIN[0]}
    nxt = next_model_after_failure(*DEEPSEEK, "analysis", kind="billing",
                                   tried=tried, chain=PROD_DUP_CHAIN)
    assert nxt == PROD_DUP_CHAIN[1]
    tried.add(nxt)
    nxt = next_model_after_failure(*nxt, "analysis", kind="rate_limit",
                                   tried=tried, chain=PROD_DUP_CHAIN)
    assert nxt == PROD_DUP_CHAIN[3]
    tried.add(nxt)
    assert next_model_after_failure(*nxt, "analysis", kind="auth", tried=tried,
                                    chain=PROD_DUP_CHAIN) == ("", "")


def test_next_model_skips_duplicate_even_if_not_dead():
    # auth failure doesn't trip the breaker, but the (model, provider) pair
    # was already tried in this walk → never retried.
    tried = {PROD_DUP_CHAIN[0], PROD_DUP_CHAIN[1]}
    nxt = next_model_after_failure(*PROD_DUP_CHAIN[1], "analysis", kind="auth",
                                   tried=tried, chain=PROD_DUP_CHAIN)
    assert nxt == PROD_DUP_CHAIN[3]


def test_next_model_marks_balance_dead_and_skips_it():
    nxt = next_model_after_failure(*DEEPSEEK, "analysis", kind="billing",
                                   get_fallback=_fallback)
    assert nxt == CHAIN[1]
    assert chain_walker._provider_is_dead("deepseek_direct")
    # rate-limit does NOT trip the breaker (transient)
    next_model_after_failure(*CHAIN[1], "analysis", kind="rate_limit",
                             get_fallback=_fallback)
    assert not chain_walker._provider_is_dead("zhipu_direct")


# ── discovery chain walk ─────────────────────────────────────────────


def _install_discovery_fakes(monkeypatch, behaviour):
    """behaviour: model -> Exception to raise (every model must raise so the
    loop terminates inside the walk; returns the list of models called)."""
    import litellm

    import v2.agents.discovery.agent as disc_mod

    monkeypatch.setattr("claude_runner._get_litellm_model",
                        lambda t="analysis": DEEPSEEK, raising=False)
    monkeypatch.setattr("claude_runner._get_litellm_fallback", _fallback,
                        raising=False)
    monkeypatch.setattr("claude_runner._safe_temperature", lambda m, t: t,
                        raising=False)
    monkeypatch.setattr("claude_runner.model_out_limit", lambda m: 4096,
                        raising=False)

    def _fake_build_tools(self, build_local_tools):
        self._project_tools = {}
        return []

    monkeypatch.setattr(disc_mod.DiscoveryAgent, "_build_tools",
                        _fake_build_tools, raising=True)
    called: list[str] = []

    async def _fake_acompletion(**kwargs):
        called.append(kwargs["model"])
        raise behaviour[kwargs["model"]]

    monkeypatch.setattr(litellm, "acompletion", _fake_acompletion, raising=False)
    return called


def _agent():
    from v2.agents.discovery.agent import DiscoveryAgent
    return DiscoveryAgent(
        message="fix the certificate download on the diploma page",
        projects=[{"id": "proj_api", "name": "v1API", "repos": {"v1API": "o/r"},
                   "tenant_id": "t1", "workspace_id": "w1"}],
        language="en",
    )


@pytest.mark.asyncio
async def test_discovery_walks_chain_on_insufficient_balance(monkeypatch):
    called = _install_discovery_fakes(monkeypatch, {
        CHAIN[0][0]: BadRequestError(BALANCE_ERR),
        # a REAL (non-provider) error on the sibling stops the walk —
        # proves we got past DeepSeek instead of bailing on it.
        CHAIN[1][0]: BadRequestError("maximum context length exceeded"),
        CHAIN[2][0]: AssertionError("should not be reached"),
    })
    report = await _agent()._run_inner()
    assert called == [CHAIN[0][0], CHAIN[1][0]]
    assert report.error.startswith("LLM call failed")
    assert report.provider_failure is False
    assert chain_walker._provider_is_dead("deepseek_direct")


@pytest.mark.asyncio
async def test_discovery_all_providers_down_flags_provider_failure(monkeypatch):
    called = _install_discovery_fakes(monkeypatch, {
        CHAIN[0][0]: BadRequestError(BALANCE_ERR),
        CHAIN[1][0]: BadRequestError("余额不足或无可用资源包,请充值"),
        CHAIN[2][0]: RateLimitError("Too Many Requests"),
    })
    report = await _agent()._run_inner()
    assert called == [m for m, _ in CHAIN]
    assert report.provider_failure is True
    assert not report.ok
    assert report.error.startswith("LLM provider unavailable")
    assert report_is_llm_failure(report)


@pytest.mark.asyncio
async def test_discovery_prod_chain_reaches_last_priority(monkeypatch):
    import v2.llm_provider_errors as lpe
    monkeypatch.setattr(lpe, "_load_chain", lambda stage: list(PROD_DUP_CHAIN))
    called = _install_discovery_fakes(monkeypatch, {
        PROD_DUP_CHAIN[0][0]: BadRequestError(BALANCE_ERR),
        PROD_DUP_CHAIN[1][0]: RateLimitError("Too Many Requests"),
        PROD_DUP_CHAIN[3][0]: BadRequestError("maximum context length exceeded"),
    })
    report = await _agent()._run_inner()
    assert called == [PROD_DUP_CHAIN[0][0], PROD_DUP_CHAIN[1][0], PROD_DUP_CHAIN[3][0]]
    assert report.error.startswith("LLM call failed")


@pytest.mark.asyncio
async def test_discovery_skips_balance_dead_primary_without_a_call(monkeypatch):
    chain_walker._mark_provider_dead("deepseek_direct")
    called = _install_discovery_fakes(monkeypatch, {
        CHAIN[0][0]: AssertionError("dead provider must be skipped"),
        CHAIN[1][0]: BadRequestError("maximum context length exceeded"),
        CHAIN[2][0]: AssertionError("should not be reached"),
    })
    await _agent()._run_inner()
    assert called == [CHAIN[1][0]]


# ── diagnosis ────────────────────────────────────────────────────────


def test_diagnosis_signal_walks_chain_on_balance(monkeypatch):
    import litellm

    from v2.agents.diagnosis import signal as sig

    monkeypatch.setattr("claude_runner._get_litellm_model",
                        lambda t="analysis": DEEPSEEK, raising=False)
    monkeypatch.setattr("claude_runner._get_litellm_fallback", _fallback,
                        raising=False)
    called = []

    class _Msg:
        content = '{"endpoint": "/x"}'

    class _Resp:
        choices = [type("C", (), {"message": _Msg()})()]

    def _fake_completion(**kwargs):
        called.append(kwargs["model"])
        if kwargs["model"] == DEEPSEEK[0]:
            raise BadRequestError(BALANCE_ERR)
        return _Resp()

    monkeypatch.setattr(litellm, "completion", _fake_completion, raising=False)
    import cost.explicit_charge as _ce
    monkeypatch.setattr(_ce, "charge_completion", lambda **kw: None, raising=False)
    out = sig._default_llm_call("extract", "t1")
    assert out == '{"endpoint": "/x"}'
    assert called == [CHAIN[0][0], CHAIN[1][0]]


@pytest.mark.asyncio
async def test_diagnosis_agent_walks_chain_on_balance(monkeypatch):
    import litellm

    import v2.agents.discovery.agent as disc_mod
    from v2.agents.diagnosis.agent import DiagnosisAgent
    from v2.agents.diagnosis.models import FailureSignal

    monkeypatch.setattr("claude_runner._get_litellm_model",
                        lambda t="analysis": DEEPSEEK, raising=False)
    monkeypatch.setattr("claude_runner._get_litellm_fallback", _fallback,
                        raising=False)
    monkeypatch.setattr("claude_runner._safe_temperature", lambda m, t: t,
                        raising=False)
    monkeypatch.setattr("contracts.model_limits.model_out_limit", lambda m: 4096,
                        raising=False)
    monkeypatch.setattr(disc_mod.DiscoveryAgent, "_build_tools",
                        lambda self, b: [], raising=True)
    import cost.explicit_charge as _ce
    monkeypatch.setattr(_ce, "charge_completion", lambda **kw: None, raising=False)
    called = []

    class _Msg:
        tool_calls = []
        content = "UNLOCALIZED"

        def model_dump(self):
            return {"role": "assistant", "content": self.content}

    class _Resp:
        choices = [type("C", (), {"message": _Msg(), "finish_reason": "stop"})()]

    async def _fake_acompletion(**kwargs):
        called.append(kwargs["model"])
        if kwargs["model"] == DEEPSEEK[0]:
            raise BadRequestError(BALANCE_ERR)
        return _Resp()

    monkeypatch.setattr(litellm, "acompletion", _fake_acompletion, raising=False)
    agent = DiagnosisAgent(
        signal=FailureSignal(error_message="No Details", endpoint="/x",
                             source="deterministic"),
        message="broken",
        projects=[{"id": "proj_api", "name": "v1API", "repos": {"v1API": "o/r"},
                   "tenant_id": "t1", "workspace_id": "w1"}],
    )
    assert await agent.diagnose() is None   # model said UNLOCALIZED
    assert called[:2] == [CHAIN[0][0], CHAIN[1][0]]


# ── orchestrator: no clarification on provider failure ──────────────


def _orch(sent):
    from v2.orchestration.spec_orchestrator import SpecOrchestrator

    async def _wa_send(phone, msg, channel, chat_id):
        sent.append(msg)
    return SpecOrchestrator(_wa_send)


def _provider_report():
    return DiscoveryReport(
        error="LLM provider unavailable: every model in the analysis chain "
              "failed for provider reasons. Last: Insufficient Balance",
        provider_failure=True,
    )


@pytest.mark.parametrize("report", [
    _provider_report(),
    DiscoveryReport(error=f"LLM call failed: {BALANCE_ERR}"),
    DiscoveryReport(error="All models in the analysis chain returned transient errors. Last: 503"),
])
def test_fallback_clarification_suppressed_on_llm_failure(report):
    o = _orch([])
    assert o._fallback_clarification_questions(report, "en") == []
    assert o._fallback_clarification_questions(report, "ar") == []


def test_fallback_clarification_still_fires_for_real_localisation_miss():
    r = DiscoveryReport(error="summary is required (no findings, plan, or analysis to derive from)")
    en = _orch([])._fallback_clarification_questions(r, "en")
    assert len(en) == 1 and "point me" in en[0].lower()


def test_outage_message_is_honest_and_localized():
    en = provider_outage_message("en")
    ar = provider_outage_message("ar")
    assert "temporary" in en and "on our side" in en and "rephrase" in en
    assert "pinpoint" not in en and "point me" not in en
    assert "مؤقت" in ar and "محفوظ" in ar
    assert "temporary" not in ar


@pytest.mark.asyncio
async def test_run_discovery_phase_provider_outage_sends_honest_message(monkeypatch):
    """End-to-end through _run_discovery_phase: an all-provider-failure
    report → honest outage message, NO clarification, session closed failed
    with the request persisted as retryable, and no fall-through to spec_gen."""
    import v2.agents.discovery as disc_pkg
    from v2.orchestration import spec_orchestrator as so

    class _FakeAgent:
        def __init__(self, **kw):
            pass

        async def run(self):
            return _provider_report()

    monkeypatch.setattr(disc_pkg, "DiscoveryAgent", _FakeAgent)
    updates, closes = [], []
    monkeypatch.setattr(so.session_manager, "update",
                        lambda sid, **kw: updates.append(kw), raising=False)
    monkeypatch.setattr(so.session_manager, "close",
                        lambda sid, reason="completed": closes.append(reason),
                        raising=False)
    monkeypatch.setattr(so.session_manager, "reply_lang",
                        lambda *a, **k: "en", raising=False)
    monkeypatch.setattr(so, "_capture_live_baseline", lambda *a, **k: None,
                        raising=False)
    sent = []
    o = _orch(sent)
    clar = []

    async def _no_clar(**kw):
        clar.append(kw)
        return True

    monkeypatch.setattr(o, "_emit_grounded_clarification", _no_clar)

    async def _no_diag(**kw):
        raise AssertionError("must not continue past a provider outage")

    monkeypatch.setattr(o, "_run_bug_diagnosis", _no_diag)
    handled = await o._run_discovery_phase(
        session={"id": "sess_x", "data": {}}, sid="sess_x",
        text="fix the certificate download", phone="+100", channel="whatsapp",
        chat_id="", projects={"proj_api": {"name": "v1API", "repos": {}}},
        language="en", tenant_id="", workspace_id="",
    )
    assert handled is True
    assert clar == []
    assert sent and sent[-1] == provider_outage_message("en")
    assert not any("pinpoint" in m for m in sent)
    assert closes == ["failed"]
    merged = {}
    for u in updates:
        merged.update(u.get("data") or {})
    assert merged["failure_reason"] == "llm_provider_unavailable"
    assert merged["failure_retryable"] is True
    assert merged["retry_message"] == "fix the certificate download"
