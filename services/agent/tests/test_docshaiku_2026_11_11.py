"""docshaiku 2026-11-11 (owner): workspace docs on Haiku 5.5 with a capped output and a
Sonnet fallback for dropped sections only, billed as their
own costs stage "workspace_docs"; Epic Understanding analysis writes its costs row; five stale
model_pricing rows refreshed (code table + migration 112, no history rewrite)."""
from __future__ import annotations

import importlib.util
import inspect
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from workspace import docs_llm as D

_AG = D.AGENTS_SECTIONS
_RS = D.REASONING_SECTIONS
_BODY = "Alpha owns billing; Beta owns the UI and calls Alpha's REST API for every screen.\n"


def _doc(titles, skip=(), stub=()):
    out = ["# W — Agent Operating Manual\n"]
    for n, t in enumerate(titles, 1):
        if t in skip:
            continue
        out.append(f"### {n}. {t}\n")
        out.append("" if t in stub else _BODY * 2)
    return "\n".join(out)


_AG_T = [t for t, _ in _AG]
_RS_T = [t for t, _ in _RS]


@pytest.fixture(autouse=True)
def _flags(monkeypatch):
    monkeypatch.delenv(D.CAP_FLAG, raising=False)
    monkeypatch.setattr(D, "_flag", lambda name, default: default)
    monkeypatch.setattr(D, "haiku_model", lambda: ("bedrock/global.anthropic.claude-haiku-5-5", "bac"))


# ── pure section helpers ───────────────────────────────────────────────────

def test_full_docs_have_no_missing_sections():
    assert D.missing_sections(_doc(_AG_T), _AG) == []
    assert D.missing_sections(_doc(_RS_T), _RS) == []


def test_dropped_or_stub_section_is_missing():
    assert D.missing_sections(_doc(_RS_T, skip={"Investigation Rules"}), _RS) == ["Investigation Rules"]
    assert D.missing_sections(_doc(_AG_T, stub={"Build Commands Table"}), _AG) == ["Build Commands Table"]


def test_cross_project_rules_is_not_counted_as_rules():
    assert D.missing_sections(_doc(_AG_T, skip={"Rules"}), _AG) == ["Rules"]


def test_subheadings_belong_to_their_section():
    text = "## 2. Project Boundaries\n#### Alpha\n" + _BODY + "#### Beta\n" + _BODY
    f = D.find_sections(text, _RS)
    assert f["Project Boundaries"][1] == len(text) and f["Project Boundaries"][2] > 100


def test_splice_inserts_in_order_and_replaces_stubs():
    base = _doc(_RS_T, skip={"Investigation Rules"}, stub={"Cross-Project Tasks"})
    extra = "### 3. Investigation Rules\n" + _BODY * 2 + "\n### 5. Cross-Project Tasks\n" + _BODY * 2
    out, done = D.splice(base, extra, _RS, ["Investigation Rules", "Cross-Project Tasks"])
    assert done == ["Investigation Rules", "Cross-Project Tasks"]
    assert D.missing_sections(out, _RS) == []
    pos = [out.index(t) for t in _RS_T]
    assert pos == sorted(pos)
    assert out.count("Cross-Project Tasks") == 1


# ── generate(): tiers, caps, cost stage ───────────────────────────────────

class _Rec:
    def __init__(self, replies):
        self.replies, self.calls = list(replies), []

    def __call__(self, prompt, model_pin=None, cap=0):
        from cost import context as cc
        c = cc.get()
        self.calls.append({"prompt": prompt, "pin": model_pin, "cap": cap, "stage": c.stage,
                           "tags": dict(c.tags or ())})
        return self.replies.pop(0)


def test_haiku_complete_doc_is_one_capped_haiku_call():
    rec = _Rec([_doc(_AG_T)])
    out = D.generate("AGENTS.md", "p", _AG, workspace_id="ws1", call=rec)
    assert out == _doc(_AG_T) and len(rec.calls) == 1
    c = rec.calls[0]
    assert c["pin"][0].endswith("claude-haiku-5-5") and c["cap"] == D.DEFAULT_MAX_TOKENS
    assert c["prompt"] == "p" + D.HAIKU_FORMAT
    assert c["stage"] == "workspace_docs"
    assert c["tags"] == {"caller": "workspace_docs.AGENTS.md", "doc": "AGENTS.md", "docs_tier": "haiku",
                         "workspace_id": "ws1"}


def test_dropped_section_goes_to_sonnet_for_that_section_only():
    extra = "### 3. Investigation Rules\n" + _BODY * 2
    rec = _Rec([_doc(_RS_T, skip={"Investigation Rules"}), extra])
    out = D.generate("REASONING.md", "PROMPT", _RS, call=rec)
    assert D.missing_sections(out, _RS) == []
    s = rec.calls[1]
    assert s["pin"] is None and s["stage"] == "workspace_docs" and s["tags"]["docs_tier"] == "sonnet_sections"
    assert s["prompt"].startswith("PROMPT") and "output ONLY" in s["prompt"] and "Investigation Rules" in s["prompt"]
    assert "System Architecture;" not in s["prompt"].split("output ONLY")[1]


def test_haiku_failure_falls_back_to_one_full_sonnet_call():
    rec = _Rec(["", _doc(_RS_T)])
    out = D.generate("REASONING.md", "p", _RS, call=rec)
    assert out == _doc(_RS_T)
    assert [c["tags"]["docs_tier"] for c in rec.calls] == ["haiku", "sonnet_full"]
    assert rec.calls[1]["pin"] is None and rec.calls[1]["cap"] == D.DEFAULT_MAX_TOKENS


def test_generate_never_raises():
    def boom(*a, **k):
        raise RuntimeError("x")
    assert D.generate("AGENTS.md", "p", _AG, call=boom) == ""


# ── the two product callers use it ────────────────────────────────────────

def test_reasoning_md_goes_through_docs_llm(monkeypatch):
    seen = {}

    def fake(doc, prompt, required, workspace_id="", project_names=()):
        seen.update(doc=doc, required=required, ws=workspace_id, prompt=prompt, names=project_names)
        return "### 1. System Architecture\n" + _BODY * 4
    monkeypatch.setattr(D, "generate", fake)
    from indexer.skill_generator import generate_workspace_reasoning_md
    out = generate_workspace_reasoning_md("ws9", "Acme", {})
    assert seen["doc"] == "REASONING.md" and seen["required"] is _RS and seen["ws"] == "ws9"
    assert seen["prompt"] == D.reasoning_prompt("Acme", "") and seen["names"] == []
    assert "System Architecture" in out


def test_agents_md_caller_uses_docs_llm_not_a_bare_analysis_call():
    from workspace import workspace_updater as wu
    src = inspect.getsource(wu.regenerate_workspace_files)
    assert 'docs_llm.generate(\n            "AGENTS.md"' in src and 'task_type="analysis"' not in src
    from indexer import skill_generator as sg
    assert 'task_type="analysis"' not in inspect.getsource(sg.generate_workspace_reasoning_md)


# ── quick_llm: cost_stage + model_pin ─────────────────────────────────────

def _fake_resp(text="ok"):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text), finish_reason="stop")],
                           usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5))


def test_quick_llm_cost_stage_and_pin(monkeypatch):
    import litellm

    import claude_runner as cr
    from cost import explicit_charge
    seen = []
    monkeypatch.setattr(litellm, "completion", lambda **kw: _fake_resp())
    monkeypatch.setattr(cr, "_get_litellm_model", lambda t: (_ for _ in ()).throw(AssertionError("no resolve")))

    def charge(**kw):
        from cost import context as cc
        seen.append((kw["kwargs"]["model"], cc.get().stage))
    monkeypatch.setattr(explicit_charge, "charge_completion", charge)
    out = cr.quick_llm([{"role": "user", "content": "x"}], task_type="analysis", max_tokens=9,
                       cost_stage="workspace_docs", model_pin=("bedrock/h", ""))
    assert out == "ok" and seen == [("bedrock/h", "workspace_docs")]


def test_quick_llm_pinned_model_never_walks_the_chain(monkeypatch):
    import litellm

    import claude_runner as cr

    def boom(**kw):
        raise TimeoutError("transient")
    monkeypatch.setattr(litellm, "completion", boom)
    monkeypatch.setattr(cr, "_is_transient_llm_error", lambda e: True)
    monkeypatch.setattr(cr, "_get_litellm_fallback",
                        lambda *a: (_ for _ in ()).throw(AssertionError("walked the chain")))
    assert cr.quick_llm([{"role": "user", "content": "x"}], model_pin=("bedrock/h", "")) == ""


def test_quick_llm_default_stage_is_unchanged(monkeypatch):
    import litellm

    import claude_runner as cr
    from cost import explicit_charge
    seen = []
    monkeypatch.setattr(litellm, "completion", lambda **kw: _fake_resp())
    monkeypatch.setattr(cr, "_get_litellm_model", lambda t: ("bedrock/m", ""))
    monkeypatch.setattr(explicit_charge, "charge_completion",
                        lambda **kw: seen.append(__import__("cost.context", fromlist=["_"]).get().stage))
    cr.quick_llm([{"role": "user", "content": "x"}], task_type="metadata")
    assert seen == ["metadata"]


# ── epics analysis records its cost ───────────────────────────────────────

def test_epic_analysis_writes_a_cost_row(monkeypatch):
    import litellm

    import claude_runner as cr
    from cost import explicit_charge
    from v2.epics import analyze
    rows = []
    monkeypatch.setattr(cr, "_get_litellm_model", lambda t: ("bedrock/global.anthropic.claude-sonnet-5-5", ""))
    monkeypatch.setattr(litellm, "completion", lambda **kw: _fake_resp('{"title": "t"}'))

    def charge(**kw):
        from cost import context as cc
        c = cc.get()
        rows.append((c.stage, c.tenant_id, dict(c.tags or ()), "metadata" in kw["kwargs"]))
    monkeypatch.setattr(explicit_charge, "charge_completion", charge)
    res = analyze.run_analysis([{"text": "doc"}], "intro", tenant_id="tenant_x")
    assert res["understanding"] == {"title": "t"}
    assert rows == [("epic_analysis", "tenant_x", {"caller": "epics.analyze"}, True)]


def test_epics_pipeline_passes_the_tenant():
    from v2.epics import pipeline
    assert "run_analysis(docs, intro, tenant_id=tenant_id)" in inspect.getsource(pipeline)


# ── pricing: code table == migration 112, peak hours ─────────────────────

def _mig():
    p = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "112_model_pricing_refresh_1111.py"
    spec = importlib.util.spec_from_file_location("m112", p)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return {(r[0], r[1]): r for r in m.NEW}, {(r[0], r[1]): r for r in m.OLD}, m


def test_migration_112_matches_the_code_table(monkeypatch):
    from cost import pricing
    monkeypatch.setattr(pricing, "_pricing_rows", lambda: {})
    new, old, m = _mig()
    assert m.revision == "112" and m.down_revision == "111" and set(new) == set(old)
    for mid in ("us.anthropic.claude-sonnet-4-6", "us.anthropic.claude-sonnet-4-6-20250929-v1:0",
                "us.anthropic.claude-haiku-4-5-20251001-v1:0"):
        r = new[("bedrock_anthropic_classic", mid)]
        assert pricing.rates_for("bedrock/" + mid) == pytest.approx(tuple(x * 100 for x in r[2:6]))
    assert pricing.price_for_model("openai/deepseek-v4-pro") == (66, 198)
    assert new[("deepseek_direct", "deepseek-v4-pro")][2:5] == (0.66, 1.98, 0.022)
    assert pricing.price_for_model("bedrock_mantle/qwen.qwen3-coder-next") == (50, 120)
    assert new[("bedrock_mantle_openweight", "qwen.qwen3-coder-next")][2:4] == (0.50, 1.20)
    g = new[("xai_direct", "grok-4.5")]
    assert pricing.price_for_model("openai/grok-4.5") == (200, 600) and g[4] == 0.30
    assert g[6] == (200_000, 4.00, 12.00, 0.60, 0.0)
    # global (non-CRIS) ids keep list price; Haiku 4.5 list is $1/$5 now
    assert pricing.price_for_model("anthropic.claude-sonnet-4-6") == (300, 1500)
    assert pricing.price_for_model("anthropic.claude-haiku-4-5-20251001") == (100, 500)


def test_migration_112_is_data_only_and_never_touches_costs():
    _new, _old, m = _mig()
    src = inspect.getsource(m)
    assert "UPDATE model_pricing" in src
    assert "costs" not in src.replace("costs row", "").split('"""', 2)[2]


@pytest.mark.parametrize("ts,mult", [
    ("2026-11-09T02:30:00+00:00", 2.0),   # Monday 02:30 UTC — peak
    ("2026-11-13T09:59:00+00:00", 2.0),   # Friday 09:59 — peak
    ("2026-11-09T04:00:00+00:00", 1.0),   # Monday 04:00 — off-peak
    ("2026-11-09T10:00:00+00:00", 1.0),
    ("2026-11-14T02:30:00+00:00", 1.0),   # Saturday — off-peak
    ("2026-11-09T05:30:00+03:00", 2.0),   # 02:30 UTC given in +03:00
])
def test_deepseek_peak_multiplier(ts, mult):
    from cost.pricing import peak_multiplier
    assert peak_multiplier("openai/deepseek-v4-pro", datetime.fromisoformat(ts)) == mult
    assert peak_multiplier("bedrock/global.anthropic.claude-sonnet-5-5", datetime.fromisoformat(ts)) == 1.0
    assert peak_multiplier("openai/deepseek-v4-pro", None) == 1.0


def test_meter_books_deepseek_peak_at_2x(monkeypatch):
    from cost import meter, pricing
    monkeypatch.setattr(pricing, "_pricing_rows", lambda: {})
    args = dict(model="openai/deepseek-v4-pro", input_tokens=2_000_000, output_tokens=1_000_000,
                cache_read_tokens=0, cache_write_tokens=0)
    monkeypatch.setattr(meter, "_peak", lambda model: 1.0)
    off = meter._cents_from_tokens(**args)
    off_m = meter._micros_for_charge("tokens", args["model"], 0, 2_000_000, 1_000_000, 0, 0, False)
    monkeypatch.setattr(meter, "_peak", lambda model: 2.0)
    assert off == round(2 * 66 + 198) and meter._cents_from_tokens(**args) == 2 * off
    assert meter._micros_for_charge("tokens", args["model"], 0, 2_000_000, 1_000_000, 0, 0, False) == 2 * off_m


def test_db_seed_mirrors_the_new_rows():
    import db
    src = inspect.getsource(db)
    assert '"deepseek-v4-pro",                              "openai_compatible", 0.66,  1.98,   0.022' in src
    assert '"us.anthropic.claude-haiku-4-5-20251001-v1:0",   "bedrock", 1.10,  5.50, 0.11' in src


# ── per-project coverage (offline A/B finding) ───────────────────────────

def test_per_project_section_missing_a_project_counts_as_missing():
    text = _doc(_RS_T)           # body names Alpha + Beta
    assert D.missing_sections(text, _RS, ["Alpha", "Beta"]) == []
    assert D.missing_sections(text, _RS, ["alpha", "BETA"]) == []          # case/punct-blind
    assert D.missing_sections(text, _RS, ["Alpha", "Gamma Svc"]) == ["Project Boundaries"]
    assert D.missing_sections(_doc(_AG_T), _AG, ["Gamma"]) == ["Project-Specific Workflows"]


def test_uncovered_project_section_is_replaced_by_sonnet_once():
    fixed = "### 2. Project Boundaries\n#### Alpha\n" + _BODY + "#### Beta\n" + _BODY + "#### Gamma\nGamma owns jobs.\n"
    rec = _Rec([_doc(_RS_T), fixed])
    out = D.generate("REASONING.md", "P", _RS, project_names=["Alpha", "Beta", "Gamma"], call=rec)
    assert [c["tags"]["docs_tier"] for c in rec.calls] == ["haiku", "sonnet_sections"]
    assert "Project Boundaries" in rec.calls[1]["prompt"].split("output ONLY")[1]
    assert out.count("Project Boundaries") == 1 and "Gamma owns jobs." in out
    assert D.missing_sections(out, _RS, ["Alpha", "Beta", "Gamma"]) == []
    pos = [out.index(x) for x in _RS_T]
    assert pos == sorted(pos)


def test_splice_keeps_a_real_section_unless_replace():
    base = _doc(_RS_T)
    extra = "### 2. Project Boundaries\n" + "Other text entirely, long enough to count as a body. " * 3
    out, done = D.splice(base, extra, _RS, ["Project Boundaries"])
    assert out.rstrip() == base.rstrip() and done == []
    out, done = D.splice(base, extra, _RS, ["Project Boundaries"], replace=True)
    assert "Other text entirely" in out and done == ["Project Boundaries"] and out.count("Project Boundaries") == 1
