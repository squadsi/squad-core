"""Tests for the /ask feature (2026-06-16).

/ask is a guardrailed Q&A command: same investigation engine as /analyze
(cloned into v2/agents/qa), but it ANSWERS a member's question in
meaningful natural language (in the message's language), refuses
('No Comment') for off-workspace / secret-revealing / high-risk questions,
and saves the answer as ASK-XXXX (reusable by /build).

Covered:
  • guardrail: refusal → fixed 'No Comment' (reason hidden); fail-CLOSED
    when the qa block is missing/garbage; engine crash → soft retry (NOT
    No Comment); answered → prose, with secrets masked + ids→names.
  • language: answer rendered in the message's language; refusal localized.
  • store: ASK- ref prefix; default AN- unchanged; to_dict /build-shape.
  • handler: ; ack-first (no slow work pre-ack);
    save only for a real answerable answer; reuses /analyze helpers.
  • ISOLATION PINS: qa never mutates discovery/deep_analysis; QAAgent
    subclasses DeepAnalysisAgent; discovery + deep_analysis files untouched
    by the qa package; /analyze + /build unchanged.
"""
from __future__ import annotations

import inspect

import pytest


def _qa_report(payload: str):
    """Build a QAReport from an emitted JSON payload via the REAL paths
    (reused discovery parser + the agent's qa/technical lifts)."""
    from v2.agents.discovery.report_parser import parse_discovery_report
    from v2.agents.qa.agent import QAAgent
    from v2.agents.qa.models import QAReport
    core = parse_discovery_report(payload)
    return QAReport(
        core=core,
        technical=QAAgent._lift_technical(payload),
        qa=QAAgent._lift_qa(payload),
    )


_ANSWER_PAYLOAD = """{
  "per_project_analysis": {"proj_admin": {"affects": true, "why": "panel", "summary": "Admin Panel adds users"}},
  "summary": "User creation flows from the admin form to the V1 API.",
  "findings": [{"text": "AddUser posts to /v1/users", "file": "proj_admin/web/users.ts", "lines": "40-60"}],
  "confidence": 0.82,
  "technical": {"call_paths": [{"summary": "form -> /v1/users -> db", "steps": ["users.ts", "UsersController"], "evidence": ["proj_admin/web/users.ts:40"]}]},
  "qa": {"answerable": true, "answer": "When you add a user in the Admin Panel, the form POSTs to /v1/users on the backend, which checks permissions then creates the record. The key STRIPE=sk_live_ABCDEFGHIJKL lives in proj_admin config.", "refusal_reason": ""}
}"""


# ── guardrail ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("reason", ["off_workspace", "secret_request", "high_risk"])
def test_refusal_renders_fixed_no_comment(reason):
    from v2.agents.qa.renderer import render_qa
    p = '{"qa":{"answerable":false,"answer":"","refusal_reason":"%s"}}' % reason
    rep = _qa_report(p)
    for lang, marker in (("en", "No Comment"), ("ar", "لا تعليق")):
        out = render_qa(rep, language=lang)
        assert marker in out, (reason, lang, out)
        # NEVER reveal which guardrail tripped
        assert reason not in out


def test_missing_qa_block_fails_closed_but_not_as_refusal():
    """A report with no parseable qa block must NOT answer (guardrail
    fails CLOSED — unchanged), but it renders as a soft engine failure,
    never the guardrail's "No Comment" (2026-07-19 incident: a legit
    answered question refused on a FORMAT miss)."""
    from v2.agents.qa.renderer import render_qa
    rep = _qa_report('{"summary": "x"}')
    assert rep.qa.answerable is False              # still fails closed
    out = render_qa(rep, language="en")
    assert "No Comment" not in out                 # but not as a refusal
    assert "try again" in out


def test_answerable_string_true_accepted():
    from v2.agents.qa.models import qa_from_json
    assert qa_from_json({"answerable": True, "answer": "a"}).answerable is True
    assert qa_from_json({"answerable": "true", "answer": "a"}).answerable is True
    # anything else → refuse
    assert qa_from_json({"answerable": "maybe", "answer": "a"}).answerable is False
    assert qa_from_json({"answerable": 1, "answer": "a"}).answerable is False


def test_engine_crash_is_soft_retry_not_no_comment():
    """A genuine LLM/parse failure (core not ok, default answerable) shows a
    soft 'try again', NOT the guardrail's No Comment."""
    from v2.agents.discovery.models import DiscoveryReport
    from v2.agents.qa.models import QAReport
    from v2.agents.qa.renderer import render_qa
    rep = QAReport(core=DiscoveryReport(error="ask failed safely: boom"))
    out = render_qa(rep, language="en")
    assert "No Comment" not in out
    assert "try again" in out.lower()


# ── answered: prose + masking + substance ───────────────────────────────

def test_answer_is_rendered_with_secrets_masked_and_ids_named():
    from v2.agents.qa.renderer import render_qa
    rep = _qa_report(_ANSWER_PAYLOAD)
    out = render_qa(rep, language="en",
                    projects=[{"id": "proj_admin", "name": "Admin Panel"}])
    assert "sk_live_ABCDEFGHIJKL" not in out          # secret masked
    assert "proj_admin" not in out                    # raw id gone
    assert "Admin Panel" in out                       # id → public name
    assert "/v1/users" in out                         # substance preserved


def test_answer_language_is_the_message_language():
    """The answer prose comes from the model already in-language; the
    renderer passes it through. (The OUTPUT LANGUAGE directive in the
    prompt is what makes the model answer in Arabic.)"""
    from v2.agents.discovery.models import WorkspaceProject
    from v2.agents.qa.prompt_builder import build_qa_user_prompt
    p = build_qa_user_prompt(
        message="كيف تعمل إضافة المستخدمين؟", language="ar", caller="/ask",
        projects=[WorkspaceProject(id="proj_x", name="X", repos={"web": {}})],
    )
    assert "OUTPUT LANGUAGE" in p and "Arabic" in p
    assert p.index("OUTPUT LANGUAGE") < p.index("WORKSPACE")


# ── store: ASK- ref + to_dict /build-shape ───────────────────────────────

def test_ask_ref_prefix(monkeypatch):
    from v2 import analysis_store
    # Hermetic: patch the db reference the function actually uses
    # (analysis_store.db.fetch_one) so no real collision query runs,
    # regardless of suite-order DB state.
    monkeypatch.setattr(analysis_store.db, "fetch_one", lambda *a, **k: None)
    ask = analysis_store.generate_analysis_ref("ASK-")
    an = analysis_store.generate_analysis_ref()  # default prefix unchanged
    assert ask.startswith("ASK-") and len(ask) == len("ASK-") + 6
    assert an.startswith("AN-") and len(an) == len("AN-") + 6


def test_qa_to_dict_is_build_compatible():
    """to_dict flattens the discovery core to the TOP LEVEL (so /build's
    rehydration reads raw_text/component_inventory) + adds qa + technical."""
    d = _qa_report(_ANSWER_PAYLOAD).to_dict()
    assert "core" not in d                  # not nested → /build works
    assert "raw_text" in d and "component_inventory" in d and "summary" in d
    assert "qa" in d and d["qa"]["answerable"] is True
    assert "technical" in d


def test_create_analysis_persists_ask_report(monkeypatch):
    from v2 import analysis_store
    captured = {}

    class _Cur:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, sql, vals): captured["sql"] = sql; captured["vals"] = vals
        def fetchone(self): return {"id": "an_x", "ref_code": "ASK-AB12CD", "tenant_id": "t1"}

    monkeypatch.setattr(analysis_store, "generate_analysis_ref", lambda p="AN-": "ASK-AB12CD")
    monkeypatch.setattr(analysis_store.db, "get_cursor", lambda: _Cur())
    row = analysis_store.create_analysis(
        tenant_id="t1", phone="p", user_message="how?", report=_qa_report(_ANSWER_PAYLOAD),
        ref_prefix="ASK-",
    )
    assert row and row["ref_code"] == "ASK-AB12CD"
    assert "INSERT INTO analyses" in captured["sql"]


def test_ask_acks_without_slow_work(monkeypatch):
    """3s ack contract: identity + project resolution stay OFF the ack path."""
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
    res = asyncio.run(A.cmd_ask(ctx, text="كيف تعمل إضافة المستخدمين؟"))
    assert res.status == "ok"
    assert called["resolve"] == 0 and called["projects"] == 0


def test_ask_handler_only_saves_answerable(monkeypatch):
    """Source-pin: cmd_ask must guard create_analysis on an answerable
    answer (never save a refusal / give a /build footer to 'No Comment')."""
    from commands.handlers import analysis as A
    src = inspect.getsource(A.cmd_ask)
    assert "answerable" in src
    assert 'ref_prefix="ASK-"' in src
    # the save is conditional on ok + answerable + non-empty answer
    assert "create_analysis" in src and "report.qa.answer" in src


# ── ISOLATION PINS ───────────────────────────────────────────────────────

def test_qa_agent_subclasses_deep_and_inherits_helpers():
    from v2.agents.deep_analysis.agent import DeepAnalysisAgent
    from v2.agents.discovery.agent import DiscoveryAgent
    from v2.agents.qa.agent import QAAgent
    assert issubclass(QAAgent, DeepAnalysisAgent)
    assert issubclass(QAAgent, DiscoveryAgent)
    for h in ("_build_tools", "_to_openai_tools", "_tenant_workspace_ids",
              "_spawn_eager_clones", "_lift_technical"):
        assert getattr(QAAgent, h) is getattr(DeepAnalysisAgent, h), h


def test_qa_does_not_mutate_discovery_or_deep():
    """qa may IMPORT discovery/deep_analysis read-only plumbing, but must
    never assign onto their modules/classes (would corrupt spec-gen +
    /analyze)."""
    import v2.agents.qa.agent as ag
    import v2.agents.qa.models as md
    import v2.agents.qa.prompt_builder as pb
    import v2.agents.qa.renderer as rn
    for mod in (ag, md, pb, rn):
        src = inspect.getsource(mod)
        for forbidden in ("DiscoveryAgent.", "DeepAnalysisAgent.", "DiscoveryReport ="):
            assert f"{forbidden} =" not in src, (mod.__name__, forbidden)


def test_discovery_and_deep_untouched_by_qa():
    """No file under discovery/ or deep_analysis/ references the qa package
    (dependency arrow points one way: qa → deep → discovery)."""
    import os
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for sub in ("discovery", "deep_analysis"):
        d = os.path.join(here, "v2", "agents", sub)
        for fn in os.listdir(d):
            if not fn.endswith(".py"):
                continue
            with open(os.path.join(d, fn), encoding="utf-8") as f:
                assert "agents.qa" not in f.read() and "import qa" not in f.read(), f"{sub}/{fn}"


def test_analyze_and_build_unchanged_engines():
    """/analyze still uses DeepAnalysisAgent, /build still routes the
    pipeline — /ask did not repoint them."""
    from commands.handlers import analysis as A
    asrc = inspect.getsource(A.cmd_analyze)
    assert "DeepAnalysisAgent" in asrc and "QAAgent" not in asrc
    bsrc = inspect.getsource(A.cmd_build)
    assert "handle_build_from_analysis" in bsrc


# ── /ask model routing: dedicated 'ask' stage with analysis fallback ─────
# /ask resolves its model from a dedicated 'ask' stage so it can be tuned
# independently of /analyze (recommended primary: deepseek-v4-pro). To keep
# deploy order-independent, it falls back to 'analysis' when 'ask' is unseeded
# — never silently dropping to the emergency Sonnet last-resort.

def test_ask_stage_prefers_ask_when_seeded(monkeypatch):
    import v2.agents.qa.agent as ag
    monkeypatch.delenv("SQ_ASK_STAGE", raising=False)
    monkeypatch.setattr("v2.stage_models.get_stage_models",
                        lambda stage: [("openai/deepseek-v4-pro", "deepseek_direct")]
                        if stage == "ask" else [])
    assert ag._ask_stage() == "ask"


def test_ask_stage_falls_back_to_analysis_when_unseeded(monkeypatch):
    import v2.agents.qa.agent as ag
    monkeypatch.delenv("SQ_ASK_STAGE", raising=False)
    # 'ask' has no rows → must fall back to 'analysis', NOT resolve to []→Sonnet
    monkeypatch.setattr("v2.stage_models.get_stage_models", lambda stage: [])
    assert ag._ask_stage() == "analysis"


def test_ask_stage_falls_back_on_lookup_error(monkeypatch):
    import v2.agents.qa.agent as ag
    monkeypatch.delenv("SQ_ASK_STAGE", raising=False)
    def _boom(stage):
        raise RuntimeError("db down")
    monkeypatch.setattr("v2.stage_models.get_stage_models", _boom)
    assert ag._ask_stage() == "analysis"  # never raises; safe default


# ── QA-only softening of the validator's "cites unread file" gate ────────
# Regression for the 2026-06-16 live failure: a broad multi-project /ask
# produced an answerable report citing files it ran out of tool budget to
# open; the shared discovery validator hard-failed it (parsed_ok=false) and
# the renderer showed "try again". The softener demotes ONLY that error for
# /ask, keeping the prose answer. See QAAgent._soften_unread_file_errors.

def _state_reads(project_ids, read_files):
    from v2.agents.discovery.models import (
        DiscoverySessionState,
        WorkspaceProject,
    )
    s = DiscoverySessionState(
        workspace_projects=[WorkspaceProject(id=p) for p in project_ids],
    )
    s.read_files = set(read_files)
    return s


def test_unread_file_citation_is_softened_not_fatal():
    """The live-failure shape: answerable report cites an UNREAD file.
    2026-07-20 (the /feature incident) generalized the /ask-only softener
    into the shared validator: the ungrounded finding is DROPPED with a
    warning and the grounded remainder ships — no hard failure, so the
    QA softener is now a no-op on this shape."""
    from v2.agents.discovery.models import DiscoveryFinding, DiscoveryReport
    from v2.agents.discovery.report_validator import validate_report
    from v2.agents.qa.agent import QAAgent

    state = _state_reads(("p1", "p2"), read_files={"p1/seo/meta.ts"})
    core = DiscoveryReport(
        summary="SEO is applied via meta tags in the layout.",
        findings=[
            DiscoveryFinding(text="meta tags set in layout", file="p1/seo/meta.ts"),
            DiscoveryFinding(text="sitemap exists", file="p2/seo/sitemap.xml"),  # UNREAD
        ],
    )
    v = validate_report(core, state)
    assert v.ok  # validator drops the unread citation instead of failing
    assert any("p2/seo/sitemap.xml" in w for w in v.warnings)
    # the unread finding is stripped; the grounded one survives
    assert [f.file for f in core.findings] == ["p1/seo/meta.ts"]

    QAAgent._soften_unread_file_errors(core, v)  # no-op now

    assert v.hard_errors == []
    assert core.ok is True
    assert [f.file for f in core.findings] == ["p1/seo/meta.ts"]


def test_softener_noop_when_all_files_read():
    """No unread citation → softener does nothing (no findings dropped,
    report already ok)."""
    from v2.agents.discovery.models import DiscoveryFinding, DiscoveryReport
    from v2.agents.discovery.report_validator import validate_report
    from v2.agents.qa.agent import QAAgent

    state = _state_reads(("p1",), read_files={"p1/seo/meta.ts"})
    core = DiscoveryReport(
        summary="SEO ok.",
        findings=[DiscoveryFinding(text="meta", file="p1/seo/meta.ts")],
    )
    v = validate_report(core, state)
    assert v.ok
    QAAgent._soften_unread_file_errors(core, v)
    assert v.ok and core.ok is True
    assert [f.file for f in core.findings] == ["p1/seo/meta.ts"]


def test_other_hard_errors_still_fail_after_softening():
    """A DIFFERENT hard error (hallucinated project id) must survive the
    softener — we only forgive unread-file citations, not real corruption."""
    from v2.agents.discovery.models import (
        DiscoveryFinding,
        DiscoveryReport,
        ProjectInvolvement,
    )
    from v2.agents.discovery.report_validator import validate_report
    from v2.agents.qa.agent import QAAgent

    state = _state_reads(("p1",), read_files={"p1/seo/meta.ts"})
    core = DiscoveryReport(
        summary="x",
        findings=[
            DiscoveryFinding(text="meta", file="p1/seo/meta.ts"),       # grounded
            DiscoveryFinding(text="ghost", file="p9/ghost.ts"),         # unread
        ],
        per_project_analysis=[
            ProjectInvolvement(project_id="p_hallucinated", affects=True,
                               why="invented", summary="not a real project"),
        ],
    )
    v = validate_report(core, state)
    assert not v.ok
    QAAgent._soften_unread_file_errors(core, v)
    # unread-file error gone, but the unknown-project error remains → fail
    assert all(not e.startswith("finding cites unread file:")
               for e in v.hard_errors)
    assert any("unknown project" in e for e in v.hard_errors)
    assert core.error != "" and core.ok is False
