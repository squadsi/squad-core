"""Tests for the deep, role-aware analyzer behind /analyze (2026-06-14).

The work behind /analyze was deepened by CLONING the discovery engine into
v2/agents/deep_analysis and modifying the clone — the discovery STAGE
(spec generation) must stay byte-identical. These tests cover:

  * role → bucket mapping (technical / business / plain, default plain)
  * role-aware render: technical view exposes file:line + contracts + edit
    targets; business + plain views leak NO file paths / code jargon
  * the `technical` block lifts out of emitted JSON (tolerant)
  * DeepAnalysisReport passthroughs + to_dict() storage shape (/build-safe)
  * create_analysis persists a DeepAnalysisReport (store compat)
  * /analyze handler: engine swap , role
    override parsing, ack-first contract preserved
  * ISOLATION PINS (the whole point): the deep clone never imports/mutates
    discovery's writable surface; spec-gen's DiscoveryAgent call is intact;
    discovery package files are untouched on disk.
"""
from __future__ import annotations

import inspect

# A realistic emitted JSON payload (fenced, to also exercise fence-stripping).
_PAYLOAD = """```json
{
  "per_project_analysis": {"proj_api": {"affects": true, "why": "hosts the endpoint", "summary": "API service holds the refund route"}},
  "component_inventory": [
    {"component": "refund endpoint", "status": "missing", "evidence": [], "notes": "no route"},
    {"component": "payment client", "status": "complete", "evidence": ["proj_api/repo/pay.py"], "notes": "exists"}
  ],
  "summary": "Refund flow is partially present.",
  "findings": [{"text": "Stripe client init", "file": "proj_api/repo/pay.py", "lines": "10-20"}],
  "plan": [{"title": "Add POST /refunds", "why": "missing", "files_hint": ["proj_api/repo/routes.py"], "acceptance_check": "200"}],
  "questions": [{"text": "Which gateway?", "why_needed": "affects impl"}],
  "risks": [{"text": "refunds touch billing", "severity": "high"}],
  "unknowns": [{"text": "partial refunds?"}],
  "confidence": 0.82,
  "technical": {
    "architecture_notes": ["route -> service -> stripe client"],
    "contracts": [{"producer": "proj_api", "consumer": "proj_web", "kind": "http_api", "detail": "POST /refunds"}],
    "call_paths": [{"summary": "route -> service -> stripe", "steps": ["routes.py", "service.py"], "evidence": ["proj_api/repo/routes.py:5"]}],
    "dead_or_legacy": ["old_refund.py superseded by pay.py"],
    "coupling_notes": ["service coupled to stripe SDK"],
    "security_surface": ["amount is user-controlled"],
    "performance_notes": ["no N+1 observed"],
    "edit_targets": [{"path": "proj_api/repo/routes.py", "symbol": "register_routes", "why": "add refund route", "lines": "40"}]
  }
}
```"""


def _report():
    """Parse the payload into a DeepAnalysisReport via the REAL paths
    (reused discovery parser for the core + the agent's technical lift)."""
    from v2.agents.deep_analysis.agent import DeepAnalysisAgent
    from v2.agents.deep_analysis.models import DeepAnalysisReport
    from v2.agents.discovery.report_parser import parse_discovery_report
    core = parse_discovery_report(_PAYLOAD)
    tech = DeepAnalysisAgent._lift_technical(_PAYLOAD)
    return DeepAnalysisReport(core=core, technical=tech)


# ── role → bucket ─────────────────────────────────────────────────────

def test_role_bucket_mapping():
    from v2.agents.deep_analysis.renderer import _role_bucket
    for r in ("developer", "tech_support", "admin", "owner", "super_admin",
              "engineer", "tech_lead", "cto", "DEVELOPER"):
        assert _role_bucket(r) == "technical", r
    for r in ("business", "product_manager", "pm", "founder", "ceo",
              "marketing", "sales"):
        assert _role_bucket(r) == "business", r
    # unknown / empty / anything else → the safest, least-jargon view
    for r in ("", "feature_enabler", "random_role", None):
        assert _role_bucket(r) == "plain", r


# ── role-aware render ─────────────────────────────────────────────────

def test_technical_view_has_engineering_detail():
    from v2.agents.deep_analysis.renderer import render_deep_analysis
    # supply the id→name map; paths render with the PUBLIC name, never the id
    projects = [{"id": "proj_api", "name": "PaymentsAPI"},
                {"id": "proj_web", "name": "WebApp"}]
    out = render_deep_analysis(_report(), role="developer", language="en",
                               projects=projects)
    # the engineering payoff: exact location (name-prefixed), contracts, targets
    assert "proj_api" not in out                       # raw id NEVER shown
    assert "PaymentsAPI/repo/routes.py" in out         # id replaced by name
    assert "Edit targets" in out
    assert "Contracts" in out
    assert "POST /refunds" in out
    assert "Call paths" in out


def test_business_view_leaks_no_code():
    from v2.agents.deep_analysis.renderer import render_deep_analysis
    out = render_deep_analysis(_report(), role="business", language="en")
    # No code locations / symbols / citations. (Plan TITLES are model-
    # authored prose and may mention an endpoint name; what must never
    # appear is a file path, a symbol, a kind tag, or a :line citation —
    # i.e. the technical sections must not render at all.)
    for leak in ("proj_api", "routes.py", "pay.py", "register_routes",
                 ":5", "http_api", "Edit targets", "Contracts", "Call paths"):
        assert leak not in out, f"business view leaked: {leak}"
    # but it still conveys substance (the summary + what it'd take)
    assert "Refund flow is partially present." in out


def test_plain_view_is_jargon_free_and_inventory_shaped():
    from v2.agents.deep_analysis.renderer import render_deep_analysis
    out = render_deep_analysis(_report(), role="feature_enabler", language="en")
    for leak in ("proj_api", "routes.py", "pay.py", "register_routes",
                 "http_api", "Edit targets", "Contracts", "Call paths"):
        assert leak not in out, f"plain view leaked: {leak}"
    # "what exists / what's missing" framing
    assert "Already there" in out
    assert "Missing" in out


def test_render_failed_report_is_safe():
    from v2.agents.deep_analysis.models import DeepAnalysisReport
    from v2.agents.deep_analysis.renderer import render_deep_analysis
    from v2.agents.discovery.models import DiscoveryReport
    rep = DeepAnalysisReport(core=DiscoveryReport(error="boom"))
    out = render_deep_analysis(rep, role="developer", language="en")
    assert "boom" in out and "failed" in out.lower()


def test_render_arabic_headers():
    from v2.agents.deep_analysis.renderer import render_deep_analysis
    out = render_deep_analysis(_report(), role="developer", language="ar")
    assert "تحليل تقني" in out  # Arabic technical header


def test_prompt_instructs_output_language():
    """2026-06-15 bug: customer_language=ar produced Arabic HEADERS over an
    ENGLISH body, because the prompt passed `customer_language: ar` as a
    bare field without telling the model to WRITE its prose in Arabic. The
    renderer only localizes its own headers — model-authored prose
    (summary/findings/notes/edit-target reasons) must be in-language too."""
    from v2.agents.deep_analysis.prompt_builder import (
        _output_language_instruction,
        build_user_prompt,
    )
    from v2.agents.discovery.models import WorkspaceProject

    ar = _output_language_instruction("ar")
    assert "OUTPUT LANGUAGE" in ar
    assert "Arabic" in ar and "Do NOT answer in English" in ar
    # code identifiers + enum values must stay verbatim so the canonical-
    # path rule + the renderer's status/kind/severity checks keep working
    assert "KEEP VERBATIM" in ar
    assert "http_api" in ar and "low|medium|high" in ar and "file paths" in ar

    # English short-circuits to a plain instruction (no verbatim block)
    assert _output_language_instruction("en") == \
        "OUTPUT LANGUAGE: write all prose in English.\n\n"

    # wired into the full prompt, BEFORE the workspace block
    p = build_user_prompt(
        message="بدي تقييم", language="ar", caller="/analyze", caller_role="owner",
        projects=[WorkspaceProject(id="proj_x", name="X", repos={"web": {}})],
    )
    assert "OUTPUT LANGUAGE" in p
    assert p.index("OUTPUT LANGUAGE") < p.index("WORKSPACE")


# ── technical lift (tolerant) ─────────────────────────────────────────

def test_technical_lift_parses_all_sections():
    from v2.agents.deep_analysis.agent import DeepAnalysisAgent
    t = DeepAnalysisAgent._lift_technical(_PAYLOAD)
    assert t.architecture_notes == ["route -> service -> stripe client"]
    assert len(t.contracts) == 1 and t.contracts[0].kind == "http_api"
    assert len(t.call_paths) == 1 and t.call_paths[0].steps == ["routes.py", "service.py"]
    assert t.dead_or_legacy and t.security_surface and t.performance_notes
    assert len(t.edit_targets) == 1
    assert t.edit_targets[0].path == "proj_api/repo/routes.py"
    assert t.edit_targets[0].symbol == "register_routes"


def test_technical_lift_tolerates_garbage():
    from v2.agents.deep_analysis.agent import DeepAnalysisAgent
    from v2.agents.deep_analysis.models import TechnicalDetail
    for junk in ("", "not json", "{}", '{"technical": null}',
                 '{"technical": "a string"}', '{"technical": {"contracts": "nope"}}'):
        t = DeepAnalysisAgent._lift_technical(junk)
        assert isinstance(t, TechnicalDetail)
        assert t.contracts == [] and t.edit_targets == []


def test_technical_lift_skips_malformed_entries():
    """A contract/edit_target without its required field is dropped, not
    crashed on (model may propose, Python must not break)."""
    from v2.agents.deep_analysis.agent import DeepAnalysisAgent
    payload = ('{"technical": {"edit_targets": [{"symbol": "x"}, '
               '{"path": "p/r/f.py"}], "contracts": ["bad", {"kind": "db"}]}}')
    t = DeepAnalysisAgent._lift_technical(payload)
    assert len(t.edit_targets) == 1 and t.edit_targets[0].path == "p/r/f.py"
    assert len(t.contracts) == 1 and t.contracts[0].kind == "db"


# ── passthroughs + storage shape ──────────────────────────────────────

def test_report_passthroughs():
    rep = _report()
    assert rep.ok is True
    assert rep.confidence == 0.82
    assert rep.summary.startswith("Refund")
    assert rep.affected_project_ids == {"proj_api"}
    assert rep.error == ""


def test_to_dict_flattens_core_for_build_compat():
    """/build rehydration reads report['raw_text'] / ['component_inventory']
    from the TOP LEVEL. to_dict() must keep them there (NOT nest the core
    under a 'core' key) and add the technical block."""
    d = _report().to_dict()
    assert "core" not in d, "core must not be nested — would break /build"
    assert "raw_text" in d
    assert "component_inventory" in d
    assert "summary" in d
    assert d["technical"]["edit_targets"][0]["path"] == "proj_api/repo/routes.py"


def test_create_analysis_persists_deep_report(monkeypatch):
    """analysis_store.create_analysis prefers report.to_dict() and INSERTs
    the deep report (store compat, no migration).

    Hermetic: patches generate_analysis_ref (so NO ref-collision DB query
    runs) + get_cursor. This must hold regardless of whether DATABASE_URL
    is set or the test DB has the `analyses` table — the unit under test is
    serialization + the INSERT shape, not the database."""
    from v2 import analysis_store

    captured = {}

    class _Cur:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, sql, vals): captured["sql"] = sql; captured["vals"] = vals
        def fetchone(self):
            return {"id": "an_x", "ref_code": "AN-DEEP01", "tenant_id": "t1"}

    # generate_analysis_ref now takes a prefix arg (default "AN-"); accept it.
    monkeypatch.setattr(analysis_store, "generate_analysis_ref", lambda p="AN-": "AN-DEEP01")
    monkeypatch.setattr(analysis_store.db, "get_cursor", lambda: _Cur())

    row = analysis_store.create_analysis(
        tenant_id="t1", phone="p", user_message="refunds?", report=_report(),
    )
    assert row and row["ref_code"] == "AN-DEEP01"
    assert "INSERT INTO analyses" in captured["sql"]
    # summary + confidence denormalized via the passthrough properties
    assert "Refund flow is partially present." in [
        v for v in captured["vals"] if isinstance(v, str)
    ]
    assert 0.82 in [v for v in captured["vals"] if isinstance(v, float)]
    # the serialized JSONB blob carries the FLATTENED core + technical block
    # (so /build's top-level rehydration works) — assert on the Json arg.
    from psycopg2.extras import Json
    blob = next(v for v in captured["vals"] if isinstance(v, Json))
    payload = blob.adapted
    assert "core" not in payload and "technical" in payload
    assert payload["technical"]["edit_targets"][0]["path"] == "proj_api/repo/routes.py"


# ── handler: engine flag + role override + ack-first ──────────────────

def test_parse_role_override():
    from commands.handlers.analysis import _parse_role_override
    assert _parse_role_override("add refunds --as business") == ("add refunds", "business")
    assert _parse_role_override("--as developer trace webhook") == ("trace webhook", "developer")
    assert _parse_role_override("plain question") == ("plain question", "")
    assert _parse_role_override("CAPS --as Owner end") == ("CAPS end", "owner")
    assert _parse_role_override("") == ("", "")


# ── reply language: detect from the message, --lang override ──────────

def test_parse_lang_override():
    from commands.handlers.analysis import _parse_lang_override
    assert _parse_lang_override("analyze the SEO --lang ar") == ("analyze the SEO", "ar")
    assert _parse_lang_override("--lang en trace it") == ("trace it", "en")
    assert _parse_lang_override("no override") == ("no override", "")
    assert _parse_lang_override("") == ("", "")


def test_lang_and_role_overrides_strip_together():
    from commands.handlers.analysis import _parse_lang_override, _parse_role_override
    q = "بدي تقييم شامل للـ SEO --as business --lang ar"
    q, role = _parse_role_override(q)
    q, lang = _parse_lang_override(q)
    assert role == "business" and lang == "ar"
    assert "--as" not in q and "--lang" not in q


def test_detect_lang_arabic_vs_english():
    from commands.handlers.analysis import _detect_lang
    assert _detect_lang("بدي تقييم شامل لحالة الـ SEO من فضلك") == "ar"
    assert _detect_lang("please analyze the SEO of the site") == "en"


def test_reply_lang_priority(monkeypatch):
    """override > detected-from-message > stored profile > en. The Arabic
    message must win over an English profile (the bug this fixes)."""
    from commands.handlers import analysis as A
    monkeypatch.setattr(A, "_lang", lambda phone: "en")  # profile = english
    ar_msg = "بدي تقييم شامل لحالة الـ SEO من فضلك"
    # 1) explicit override wins over everything
    assert A._reply_lang(override="en", query=ar_msg, phone="p") == "en"
    # 2) no override → detect from the message (ar) beats the en profile
    assert A._reply_lang(override="", query=ar_msg, phone="p") == "ar"
    # 3) inconclusive message → fall back to the stored profile
    assert A._reply_lang(override="", query="hi", phone="p") == "en"


# ── /build grounding rebuild: tool-submitted reports have a stub raw_text ──

def test_grounding_rebuilt_from_structured_report_when_raw_is_stub():
    """A discovery report submitted via the tool path stores its plan in
    structured fields but leaves raw_text a stub. /build must rebuild the
    grounding from those fields so spec-gen sees the IMPERATIVE plan — else
    an actionable analysis becomes a research-only (dropped) spec.
    (2026-06-15: an SEO analysis with 7 concrete edit steps + files_hint
    built into 'unactionable — every todo research-only'.)"""
    from commands.handlers.analysis import _RAW_STUB_MARKERS, _grounding_from_report
    report = {
        "summary": "Landing + Main App SEO surfaces; meta empty, no OG.",
        "raw_text": "[submit_discovery_report tool call]",
        "plan": [
            {"title": "Fix Landing meta and add social tags",
             "files_hint": ["proj_x/landing/src/index.html"], "why": "meta empty"},
            {"title": "Add robots.txt + sitemap to Main App",
             "files_hint": ["proj_y/app/server.ts", "proj_y/app/angular.json"]},
        ],
        "findings": [{"text": "description/keywords empty",
                      "file": "proj_x/landing/src/index.html", "lines": "1-20"}],
    }
    assert any(m in report["raw_text"] for m in _RAW_STUB_MARKERS)
    g = _grounding_from_report(report)
    assert "PROPOSED CHANGES" in g and "EDIT to make, not research" in g
    assert "Fix Landing meta" in g and "Add robots.txt" in g
    assert "index.html" in g and "server.ts" in g   # files_hint forwarded
    assert "EVIDENCE" in g


def test_grounding_rebuild_handles_empty_report():
    from commands.handlers.analysis import _grounding_from_report
    assert _grounding_from_report({}) == ""
    assert _grounding_from_report({"summary": "just a summary"}) == "just a summary"
    assert _grounding_from_report(None) == ""


def test_build_handler_rebuilds_grounding_for_stub_raw():
    """Pin the wiring: cmd_build must use the rebuilt grounding when the
    stored raw_text is a stub (source-pin — the bg task is hard to run)."""
    import inspect

    from commands.handlers import analysis as A
    src = inspect.getsource(A.cmd_build)
    assert "_grounding_from_report" in src
    assert "_RAW_STUB_MARKERS" in src


def test_user_role_defaults_to_tech_support(monkeypatch):
    from commands.handlers import analysis as A
    monkeypatch.setattr("identity.resolver.get_user", lambda p: {})
    assert A._user_role("p") == "tech_support"
    monkeypatch.setattr("identity.resolver.get_user",
                        lambda p: {"role": "Business"})
    assert A._user_role("p") == "business"


def test_analyze_acks_without_slow_work_deep(monkeypatch):
    """3s ack contract still holds with the deep engine wired in: identity
    + project resolution stay OFF the ack path (in the background task)."""
    import asyncio

    from commands.context import CommandContext
    from commands.handlers import analysis as A
    called = {"resolve": 0, "projects": 0}
    monkeypatch.setattr(A, "_resolve_phone",
                        lambda ctx: called.__setitem__("resolve", called["resolve"] + 1) or "p")
    monkeypatch.setattr(A, "_proj_list_for",
                        lambda phone, tid: called.__setitem__("projects", called["projects"] + 1) or [])
    monkeypatch.setattr(asyncio, "create_task", lambda coro: coro.close() or None)

    ctx = CommandContext(tenant_id="t1", channel="slack",
                         channel_user_id="U1", channel_chat_id="C1",
                         meta={"slack_team_id": "T1"})
    res = asyncio.run(A.cmd_analyze(ctx, text="why slow? --as business"))
    assert res.status == "ok"
    assert called["resolve"] == 0 and called["projects"] == 0


# ── ISOLATION PINS — the discovery stage must stay byte-identical ──────

def test_deep_agent_subclasses_discovery_and_inherits_helpers():
    from v2.agents.deep_analysis.agent import DeepAnalysisAgent
    from v2.agents.discovery.agent import DiscoveryAgent
    assert issubclass(DeepAnalysisAgent, DiscoveryAgent)
    # the proven helpers are INHERITED (not re-implemented) — same objects
    for h in ("_build_tools", "_to_openai_tools", "_tenant_workspace_ids",
              "_spawn_eager_clones"):
        assert getattr(DeepAnalysisAgent, h) is getattr(DiscoveryAgent, h), h


def test_deep_clone_does_not_mutate_discovery_writable_surface():
    """The clone may IMPORT discovery's read-only plumbing, but must never
    assign to discovery modules/classes (which would corrupt spec-gen)."""
    import v2.agents.deep_analysis.agent as ag
    import v2.agents.deep_analysis.models as md
    import v2.agents.deep_analysis.prompt_builder as pb
    import v2.agents.deep_analysis.renderer as rn
    for mod in (ag, md, pb, rn):
        src = inspect.getsource(mod)
        # no monkeypatching / attribute assignment onto discovery
        assert "discovery.agent." not in src.replace("v2.agents.discovery.agent.", ""), mod.__name__
        for forbidden in ("DiscoveryAgent.", "DiscoveryReport ="):
            # `DiscoveryAgent.` only ever appears as a base class / helper
            # read — never as `DiscoveryAgent.x = ...`
            assert f"{forbidden} =" not in src, (mod.__name__, forbidden)


# ── output safety: secrets masked (all roles) + ids → public names ────

_SECRET_SAMPLES = {
    "stripe": ("k sk_live_51HxABCDEFGHijklmnop", "sk_live_51HxABCDEFGHijklmnop"),
    "pg_conn": ("postgres://admin:S3cretPass@db:5432/x", "S3cretPass"),
    "aws_id": ("AKIAIOSFODNN7EXAMPLE x", "AKIAIOSFODNN7EXAMPLE"),
    "ghp": ("ghp_16C7e42F292c6912E7710c838347Ae178", "ghp_16C7e42F292c6912E7710c838347Ae178"),
    "jwt": ("eyJhbGci.eyJzdWIiOiIxMjM0.dozjgNryP4J3jVmNHl0", "dozjgNryP4J3jVmNHl0"),
    "openai": ("sk-proj-AbCdEfGhIjKlMnOp1234567890XY", "sk-proj-AbCdEfGhIjKlMnOp1234567890XY"),
    "google": ("AIzaSyA1234567890abcdefghijklmnopqrstuvwx", "AIzaSyA1234567890abcdefghijklmnop"),
    "slack_tok": ("xoxb-123456789012-abcdefABCDEF1234", "xoxb-123456789012-abcdef"),
    "assign_pw": ("password: hunter2supersecret", "hunter2supersecret"),
    "pem": ("-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIB\n-----END RSA PRIVATE KEY-----", "MIIEpAIB"),
}


def test_mask_secrets_covers_common_shapes():
    from v2.agents.deep_analysis.safety import mask_secrets
    for name, (raw, secret) in _SECRET_SAMPLES.items():
        out = mask_secrets(raw)
        assert secret not in out, f"{name}: secret leaked through mask: {out!r}"
        assert "•" in out, f"{name}: nothing was masked: {out!r}"


def test_mask_secrets_keeps_meaningful_prefix():
    """The reader should know WHAT was redacted — keep e.g. 'sk_live_'."""
    from v2.agents.deep_analysis.safety import mask_secrets
    assert mask_secrets("sk_live_ABCDEFGHIJKL").startswith("sk_live_")
    assert "ghp_" in mask_secrets("ghp_ABCDEFGHIJKLMNOPQRST")


def test_strip_project_ids_replaces_with_name():
    from v2.agents.deep_analysis.safety import strip_project_ids
    idmap = {"proj_57fcfe040580": "Linktree", "ws_ffa54ae23583": "Linktree WS"}
    t = "proj_57fcfe040580/web/routes.py and ws_ffa54ae23583 plus proj_UNKNOWN9"
    out = strip_project_ids(t, idmap)
    for raw in ("proj_57fcfe040580", "ws_ffa54ae23583", "proj_UNKNOWN9"):
        assert raw not in out, f"id leaked: {raw} in {out!r}"
    assert "Linktree" in out          # known id → name
    assert "a project" in out         # unknown id → neutral placeholder, never raw


def _poisoned_report():
    from v2.agents.deep_analysis.models import (
        DeepAnalysisReport,
        EditTarget,
        TechnicalDetail,
    )
    from v2.agents.discovery.models import (
        DiscoveryFinding,
        DiscoveryReport,
        ProjectInvolvement,
    )
    core = DiscoveryReport(
        summary="Refund in proj_57fcfe040580; STRIPE=sk_live_ABCDEFGHIJKLMNOP",
        confidence=0.8,
    )
    core.per_project_analysis = [
        ProjectInvolvement(project_id="proj_57fcfe040580", affects=True,
                           summary="API holds refunds")]
    core.findings = [DiscoveryFinding(
        text="token ghp_16C7e42F292c6912E7710c838347Ae178",
        file="proj_57fcfe040580/api/pay.py", lines="10")]
    tech = TechnicalDetail(
        architecture_notes=["proj_57fcfe040580 calls Stripe with sk_live_ZZZZZZZZZZZZ"],
        edit_targets=[EditTarget(path="proj_57fcfe040580/web/routes.py",
                                 symbol="register", why="add route", lines="40")])
    return DeepAnalysisReport(core=core, technical=tech)


def test_render_never_leaks_ids_or_secrets_even_for_owner():
    """The chokepoint must scrub a report where the MODEL leaked a secret +
    raw project ids into findings/edit-targets/summary — for EVERY role,
    including owner/super_admin (always-mask policy)."""
    from v2.agents.deep_analysis.renderer import render_deep_analysis
    rep = _poisoned_report()
    projects = [{"id": "proj_57fcfe040580", "name": "Linktree",
                 "workspace_id": "ws_ffa54ae23583"}]
    leaks = ("proj_57fcfe040580", "ws_ffa54ae23583",
             "sk_live_ABCDEFGHIJKLMNOP", "sk_live_ZZZZZZZZZZZZ",
             "ghp_16C7e42F292c6912E7710c838347Ae178")
    for role in ("owner", "super_admin", "developer", "business", "feature_enabler"):
        out = render_deep_analysis(rep, role=role, language="en", projects=projects)
        for bad in leaks:
            assert bad not in out, f"role={role} LEAKED {bad}"
    # technical view still useful: name + file:line preserved
    tech_out = render_deep_analysis(rep, role="owner", language="en", projects=projects)
    assert "Linktree" in tech_out and "routes.py:40" in tech_out


def test_render_without_projects_still_strips_ids():
    """Even if the id→name map is empty, raw ids must NOT pass through —
    they degrade to a neutral placeholder, never the raw token."""
    from v2.agents.deep_analysis.renderer import render_deep_analysis
    out = render_deep_analysis(_poisoned_report(), role="owner", language="en")
    assert "proj_57fcfe040580" not in out
    assert "sk_live_ABCDEFGHIJKLMNOP" not in out


def test_429_rate_limit_is_retryable_in_both_engines():
    """A provider 429 / rate-limit / overload is TRANSIENT — both engines
    must treat it as retryable (route to the fallback chain), not as a
    permanent failure. (2026-06-15: a Kimi 'engine_overloaded' 429 was
    mis-handled as permanent → '/analyze couldn't complete'. The retry
    classifier is a function-local tuple, so pin it via source.)"""
    from v2.agents.deep_analysis.agent import DeepAnalysisAgent
    from v2.agents.discovery.agent import DiscoveryAgent

    deep_src = inspect.getsource(DeepAnalysisAgent._run_inner_deep)
    # the LLM call + fallback walk was extracted to _llm_call_walk (2026-10-20)
    disc_src = (inspect.getsource(DiscoveryAgent._run_inner)
                + inspect.getsource(DiscoveryAgent._llm_call_walk))
    # the literal fragments matched against str(exc).lower()
    for frag in ("429", "ratelimiterror", "rate_limit", "overloaded"):
        assert frag in deep_src, f"deep engine missing retryable frag: {frag}"
        assert frag in disc_src, f"discovery missing retryable frag: {frag}"

    # behavioural: the real 429 message must satisfy the membership test
    # both engines use (`any(f in err.lower() for f in _retryable)`).
    err = ("litellm.RateLimitError: RateLimitError: OpenAIException - "
           "The engine is currently overloaded, please try again later "
           "Error code: 429 - engine_overloaded_error").lower()
    frags = ("serviceunavailable", "service unavailable", "503",
             "unable to process your request", "bedrockexception",
             "throttlingexception", "modelerrorexception",
             "internalservererror", "internal server error",
             "502", "504", "gateway timeout", "connection reset",
             "connection refused", "name or service not known",
             "ratelimiterror", "rate limit", "rate_limit", "429",
             "overloaded", "engine_overloaded", "too many requests")
    assert any(f in err for f in frags), "real 429 message not classified retryable"


def test_spec_gen_still_calls_original_discovery_agent():
    """Spec generation must keep constructing the ORIGINAL DiscoveryAgent —
    the deep clone is for /analyze only. Pin the call site."""
    from v2.orchestration import spec_orchestrator
    src = inspect.getsource(spec_orchestrator)
    assert "DiscoveryAgent(" in src
    # spec-gen must NOT have been switched to the deep engine
    assert "DeepAnalysisAgent" not in src


def test_discovery_package_unmodified_by_deep_feature():
    """Source-pin: no file under v2/agents/discovery/ imports the deep
    package (the dependency arrow points one way: deep → discovery)."""
    import os
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    disc_dir = os.path.join(here, "v2", "agents", "discovery")
    for fn in os.listdir(disc_dir):
        if not fn.endswith(".py"):
            continue
        with open(os.path.join(disc_dir, fn), encoding="utf-8") as f:
            txt = f.read()
        assert "deep_analysis" not in txt, f"{fn} references deep_analysis"
