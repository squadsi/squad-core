"""Coverage-repair escalation + explicit-requirement classification
(2026-07-17 dumb-clarify incident, spec_fc60c92e). Both levers are flag-OFF by
default (a deploy changes nothing) and the helpers never raise."""
import flags
from v2.orchestration import coverage_escalation as ce

# ── flags default OFF ─────────────────────────────────────────────────

def test_flags_default_off(monkeypatch):
    monkeypatch.setattr(flags, "is_on", lambda k, **kw: False)
    assert ce.escalation_enabled() is False
    assert ce.explicit_never_deferred_enabled() is False


def test_flags_never_raise(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("flag store down")
    monkeypatch.setattr(flags, "is_on", boom)
    assert ce.escalation_enabled() is False           # swallowed → off
    assert ce.explicit_never_deferred_enabled() is False


# ── strong-model detection ────────────────────────────────────────────

def test_is_strong_model():
    assert ce.is_strong_model("bedrock/us.anthropic.claude-sonnet-5")
    assert ce.is_strong_model("bedrock/us.anthropic.claude-opus-4-8")
    assert ce.is_strong_model("bedrock/grok-4.5")
    # the weak drivers of the incident are NOT strong
    assert not ce.is_strong_model("openai/deepseek-v4-pro")
    assert not ce.is_strong_model("bedrock/qwen.qwen3-coder-next")
    assert not ce.is_strong_model("bedrock/glm-5")
    assert not ce.is_strong_model("bedrock/kimi-k2.7-code-highspeed")
    assert not ce.is_strong_model("")


def test_strong_model_for_picks_highest_priority_strong(monkeypatch):
    # ladder ordered strong-first (the real spec_generation shape)
    ladder = [
        ("bedrock/us.anthropic.claude-sonnet-5", "bedrock_anthropic_classic"),
        ("openai/deepseek-v4-pro", "deepseek_direct"),
    ]
    monkeypatch.setattr("v2.stage_models.get_stage_models", lambda s: ladder)
    assert ce.strong_model_for("spec_generation") == "bedrock/us.anthropic.claude-sonnet-5"


def test_strong_model_for_skips_weak_finds_strong_deeper(monkeypatch):
    ladder = [
        ("openai/deepseek-v4-pro", "deepseek_direct"),
        ("bedrock/grok-4.5", "xai_direct"),
    ]
    monkeypatch.setattr("v2.stage_models.get_stage_models", lambda s: ladder)
    assert ce.strong_model_for("spec_generation") == "bedrock/grok-4.5"


def test_strong_model_for_none_when_all_weak(monkeypatch):
    ladder = [("openai/deepseek-v4-pro", "x"), ("bedrock/glm-5", "y")]
    monkeypatch.setattr("v2.stage_models.get_stage_models", lambda s: ladder)
    assert ce.strong_model_for("spec_generation") == ""


def test_strong_model_for_never_raises(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("db down")
    monkeypatch.setattr("v2.stage_models.get_stage_models", boom)
    assert ce.strong_model_for("spec_generation") == ""


# ── should_escalate ───────────────────────────────────────────────────

def test_should_escalate_weak_current_flag_on(monkeypatch):
    monkeypatch.setattr(flags, "is_on", lambda k, **kw: True)
    # weak current + strong target available → escalate
    assert ce.should_escalate("openai/deepseek-v4-pro",
                              "bedrock/us.anthropic.claude-sonnet-5") is True


def test_no_escalate_when_already_strong(monkeypatch):
    monkeypatch.setattr(flags, "is_on", lambda k, **kw: True)
    # already on a strong model → escalating to same class won't help
    assert ce.should_escalate("bedrock/us.anthropic.claude-sonnet-5",
                              "bedrock/us.anthropic.claude-sonnet-5") is False


def test_no_escalate_when_flag_off(monkeypatch):
    monkeypatch.setattr(flags, "is_on", lambda k, **kw: False)
    assert ce.should_escalate("openai/deepseek-v4-pro",
                              "bedrock/us.anthropic.claude-sonnet-5") is False


def test_no_escalate_without_strong_target(monkeypatch):
    monkeypatch.setattr(flags, "is_on", lambda k, **kw: True)
    assert ce.should_escalate("openai/deepseek-v4-pro", "") is False


# ── pin_model contextmanager ──────────────────────────────────────────

def test_pin_model_sets_and_restores():
    from claude_runner import _model_override_var
    assert _model_override_var.get() == ""            # baseline
    with ce.pin_model("bedrock/us.anthropic.claude-sonnet-5"):
        assert _model_override_var.get() == "bedrock/us.anthropic.claude-sonnet-5"
    assert _model_override_var.get() == ""            # restored


def test_pin_model_empty_is_noop():
    from claude_runner import _model_override_var
    with ce.pin_model(""):
        assert _model_override_var.get() == ""        # unchanged
    assert _model_override_var.get() == ""


# ── explicit vs adjacent classification ───────────────────────────────

# The real ticket request (Arabic prose + English requirement words).
_TICKET_REQUEST = (
    "ادارة التذاكر في لوحة التحكم غير صحيح ويوجد به اخطاء\n"
    "يجب اعادة بناؤه والاهتمام بالنقاط التالية\n"
    "1- managing the ticket\n2- replies\n3- changing ticket status\n"
    "4- show correct information ( name - email - company name - phone number )"
)


def test_explicit_asks_classified_explicit():
    # exactly the discovery component names from spec_ce330's inventory
    comps = ["managing the ticket", "changing ticket status",
             "show correct information (name - email - company name)"]
    split = ce.classify_uncovered(_TICKET_REQUEST, comps)
    assert set(split["explicit"]) == set(comps)
    assert split["adjacent"] == []


def test_single_token_explicit_match():
    split = ce.classify_uncovered(_TICKET_REQUEST, ["replies"])
    assert split["explicit"] == ["replies"]           # exact single-token ask


def test_adjacent_scope_not_explicit():
    # discovery-surfaced scope the customer never mentioned
    comps = ["analytics dashboard", "email notification digest"]
    split = ce.classify_uncovered(_TICKET_REQUEST, comps)
    assert split["explicit"] == []
    assert set(split["adjacent"]) == set(comps)


def test_shared_filler_token_alone_is_not_explicit():
    # shares only the family-filler 'ticket' with the request → NOT explicit
    split = ce.classify_uncovered(_TICKET_REQUEST, ["backend ticket APIs"])
    assert split["explicit"] == []
    assert split["adjacent"] == ["backend ticket APIs"]


def test_mixed_split():
    comps = ["managing the ticket", "analytics dashboard"]
    split = ce.classify_uncovered(_TICKET_REQUEST, comps)
    assert split["explicit"] == ["managing the ticket"]
    assert split["adjacent"] == ["analytics dashboard"]


# ── non-Latin (Arabic) request: matcher is blind → never defer the explicit ask ──

# The real ticket (live 2026-09-15): a PURE-Arabic request whose only English
# words live in Squad's OWN discovery components. The ASCII tokenizer sees ZERO
# request tokens, so the old code dumped every point into `adjacent` and asked
# the customer to defer their OWN explicit request.
_CERT_REQUEST = (
    "يوجد مشكلة في بوابة التعلم - صفحة شهاداتي عند الضغط على تنزيل الشهادة تظهر "
    "رسالة خطأ ولا تنزل الشهادة. المشكلة على الدورات العادية لا يمكن تنزيل الشهادة"
)


def test_pure_arabic_request_never_defers_the_explicit_ask():
    # the exact component Squad wrongly asked about
    comps = ["Regular course certificate PDF download (download button action)"]
    split = ce.classify_uncovered(_CERT_REQUEST, comps)
    assert set(split["explicit"]) == set(comps)   # must-cover, never asked
    assert split["adjacent"] == []                # nothing offered for deferral


def test_blind_matcher_detected_for_pure_arabic():
    assert ce._matcher_is_blind(_CERT_REQUEST, ce._tokens(_CERT_REQUEST)) is True
    # a mixed request (Arabic prose + English requirement words) is NOT blind —
    # its English tokens still classify explicit vs adjacent normally.
    assert ce._matcher_is_blind(_TICKET_REQUEST, ce._tokens(_TICKET_REQUEST)) is False


def test_english_request_unaffected_by_blind_guard():
    # a normal English request still splits explicit vs adjacent (no over-cover)
    req = "the certificate download button on my certificates page is broken"
    split = ce.classify_uncovered(req, ["certificate download button", "invoice export"])
    assert "certificate download button" in split["explicit"]
    assert split["adjacent"] == ["invoice export"]


def test_classify_strips_validator_decoration():
    comps = ["managing the ticket (addressed_by_todo='x' does not match any todo)"]
    split = ce.classify_uncovered(_TICKET_REQUEST, comps)
    assert split["explicit"] == comps                 # decoration ignored for match


def test_classify_never_raises_on_bad_input():
    split = ce.classify_uncovered(None, None)
    assert split == {"explicit": [], "adjacent": []}
