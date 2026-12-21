"""test_po_audit.py — /po Phase 0 capability audit (PRODUCT_OWNER_PLAN.md).

The whole point of P0 is that the audit must not trust itself (burn B2).
These tests pin the trust rules STRUCTURALLY: no-evidence ✅ degrades,
low-confidence ✅/❌ degrades, malformed judge output degrades, external
capabilities never pretend the repo answered them, and budgets hold.
"""
from __future__ import annotations

import json

from v2.po_audit import (
    CONFIDENCE_FLOOR,
    MAX_CAPABILITIES,
    MAX_QUERIES_PER_CAP,
    enforce_degradation,
    parse_capabilities,
)

# ── enforce_degradation: the B2 trust rule ───────────────────────────────


def test_confident_have_with_evidence_survives():
    out = enforce_degradation(
        {"status": "have", "confidence": 0.92, "summary": "s",
         "evidence_refs": [0, 2]},
        evidence_count=5,
    )
    assert out["status"] == "have"
    assert out["degraded"] == []


def test_have_without_evidence_degrades():
    out = enforce_degradation(
        {"status": "have", "confidence": 0.95}, evidence_count=0)
    assert out["status"] == "partial"
    assert "have_without_evidence" in out["degraded"]


def test_low_confidence_have_degrades():
    out = enforce_degradation(
        {"status": "have", "confidence": CONFIDENCE_FLOOR - 0.1},
        evidence_count=3,
    )
    assert out["status"] == "partial"
    assert "low_confidence" in out["degraded"]


def test_low_confidence_missing_degrades_too():
    # a confident-sounding ❌ is what builds duplicate modules
    out = enforce_degradation(
        {"status": "missing", "confidence": 0.4}, evidence_count=2)
    assert out["status"] == "partial"
    assert "low_confidence" in out["degraded"]


def test_partial_never_needs_degrading():
    out = enforce_degradation(
        {"status": "partial", "confidence": 0.2}, evidence_count=0)
    assert out["status"] == "partial"


def test_malformed_judge_output_degrades():
    for junk in ({}, {"status": "definitely!"}, {"status": None},
                 "not-a-dict", None):
        out = enforce_degradation(junk, evidence_count=3)
        assert out["status"] == "partial", junk


def test_confidence_junk_is_zero_not_crash():
    out = enforce_degradation(
        {"status": "have", "confidence": "very high"}, evidence_count=3)
    assert out["status"] == "partial"
    assert out["confidence"] <= CONFIDENCE_FLOOR


# ── parse_capabilities: budgets + junk tolerance ─────────────────────────


def test_parse_caps_at_max_capabilities():
    raw = json.dumps({"capabilities": [
        {"title": f"cap {i}", "search_hints": ["a"]} for i in range(30)
    ]})
    caps = parse_capabilities(raw)
    assert len(caps) == MAX_CAPABILITIES


def test_parse_caps_hints_bounded_and_junk_dropped():
    raw = json.dumps({"capabilities": [
        {"title": "csv export", "kind": "internal",
         "search_hints": ["a", "b", "c", "d", "e", "f"]},
        {"no_title": True},
        "junk",
        {"title": "market fit", "kind": "external"},
        {"title": "weird kind", "kind": "quantum"},
    ]})
    caps = parse_capabilities(raw)
    assert len(caps) == 3
    assert len(caps[0]["search_hints"]) == MAX_QUERIES_PER_CAP
    assert caps[1]["kind"] == "external"
    assert caps[2]["kind"] == "internal"  # unknown kind → internal (auditable)


def test_parse_caps_fenced_json_and_garbage():
    assert parse_capabilities("```json\n{\"capabilities\":[{\"title\":\"x\"}]}\n```")
    assert parse_capabilities("total garbage") == []
    assert parse_capabilities("") == []


# ── run_audit orchestration pins (no LLM, no db) ─────────────────────────


def test_external_capability_never_audited_against_code(monkeypatch):
    import v2.po_audit as pa

    monkeypatch.setattr(pa, "persist_run", lambda run: None)
    monkeypatch.setattr(
        pa, "decompose_goal",
        lambda goal, names, tenant_id: [
            {"key": "cap_1", "title": "legal e-invoicing", "story": "",
             "kind": "external", "search_hints": ["invoice"]},
            {"key": "cap_2", "title": "csv export", "story": "",
             "kind": "internal", "search_hints": ["csv"]},
        ])
    monkeypatch.setattr(
        pa, "gather_evidence",
        lambda cap, tenant_id, workspace_id: [{"kind": "endpoint",
                                               "name": "export_csv"}])
    monkeypatch.setattr(
        pa, "judge_capability",
        lambda cap, ev, tenant_id: {"status": "have", "confidence": 0.9,
                                    "evidence_refs": [0]})
    run = pa.run_audit(tenant_id="t1", workspace_id="w1", goal="sell invoicing")
    assert run["status"] == "done"
    v1 = run["capabilities"][0]["verdict"]
    assert v1["status"] == "external_unverified"      # B5: never code-audited
    v2 = run["capabilities"][1]["verdict"]
    assert v2["status"] == "have"
    assert run["stats"]["llm_calls"] == 2             # decompose + 1 judge


def test_empty_decomposition_fails_cleanly(monkeypatch):
    import v2.po_audit as pa
    monkeypatch.setattr(pa, "persist_run", lambda run: None)
    monkeypatch.setattr(pa, "decompose_goal", lambda goal, names, tenant_id: [])
    run = pa.run_audit(tenant_id="t1", workspace_id="w1", goal="???")
    assert run["status"] == "failed"
    assert run["stats"]["error"] == "decomposition_empty"


def test_run_audit_never_raises(monkeypatch):
    import v2.po_audit as pa
    monkeypatch.setattr(pa, "persist_run", lambda run: None)
    monkeypatch.setattr(
        pa, "decompose_goal",
        lambda goal, names, tenant_id: (_ for _ in ()).throw(RuntimeError("boom")))
    run = pa.run_audit(tenant_id="t1", workspace_id="w1", goal="g")
    assert run["status"] == "failed"


# ── wiring pins ──────────────────────────────────────────────────────────


def test_llm_calls_are_tagged_po_audit():
    import inspect

    import v2.po_audit as pa
    src = inspect.getsource(pa._po_llm)
    assert 'stage="po_audit"' in src
    assert "charge_completion" in src
    assert "mark_skip_hook_charge" in src


def test_admin_endpoints_are_super_admin_gated():
    import pathlib
    src = (pathlib.Path(__file__).resolve().parents[1]
           / "api" / "admin_po.py").read_text()
    assert src.count("verify_super_admin") >= 4  # import + 3 endpoints
    assert "/api/admin/po/audit" in src


def test_router_registered_in_main():
    """Mounted through router_registry (squad-core: main.py mounts every core router from it)."""
    import pathlib
    src = (pathlib.Path(__file__).resolve().parents[1] / "router_registry.py").read_text(encoding="utf-8")
    assert "api.admin_po:router" in src
