"""2026-10-15 — adversarial SECURITY critic (authorization gate), Slice 1.

The Acme MCP PR shipped as a SUCCESS with cross-company data leakage, a token
in returned data, a silent except, mixed ID kinds, and load-all-then-filter-in-Python
— none caught, because the pipeline's only independent reviewer (critic_llm) judges
RED→GREEN, not SECURITY. This module adds the missing security lens panel seeded with
the founder's hard rules. Slice 1 is the PURE + injectable engine, shadow + unwired
(mirrors how critic_gate/critic_llm landed).

py3.9 local can't import the v2.* chain (PEP-604 in identity/github_token), so these
are source-level assertions — the precedent for the other v2 critic/pipeline tests.
"""
from __future__ import annotations

import os

_AGENT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_CS = os.path.join(_AGENT_DIR, "v2", "critic_security.py")


def _src() -> str:
    return open(_CS, encoding="utf-8").read()


def _lens_block() -> str:
    return _src().split("SECURITY_LENSES", 1)[1].split("def security_mode", 1)[0]


def test_founder_rules_are_lenses():
    block = _lens_block()
    for key in ("authorization", "data_exposure", "error_handling",
                "query_correctness", "input_validation", "duplication"):
        assert f'"key": "{key}"' in block, f"missing security lens: {key}"


def test_founder_rules_encoded_in_the_lens_block():
    """Assert against the LENS BLOCK only — not the docstring — so gutting a lens's
    text actually fails the test (fable R3)."""
    block = _lens_block()
    # authorization: every id checked against caller company IN SQL (not Python)
    assert "IN SQL" in block and "company" in block.lower()
    assert "Python" in block  # explicitly rejects Python-side ownership filtering
    # data_exposure: token/secret must not be in returned data
    assert "token" in block.lower() and "returned data" in block
    # error_handling: no silent except pass/return/continue
    assert "except:" in block and "pass" in block
    # query_correctness: SQL-not-Python count, N+1, no mixed id kinds
    assert "N+1" in block and "page_size=1000000" in block
    assert "course_id vs company_course_id" in block or "two DIFFERENT id kinds" in block
    # input_validation: validate before the DB (dates YYYY-MM-DD)
    assert "YYYY-MM-DD" in block
    # duplication (rule 8): copy view/query logic instead of a shared service
    assert "SHARED service" in block and ("certificate" in block.lower() or "notification loop" in block)


def test_security_framing_not_proof_framing():
    """refuted = a real security DEFECT exists (not 'no RED→GREEN'); multi-tenant;
    must not fabricate."""
    sysblock = _src()
    assert "MULTI-TENANT" in sysblock
    assert "company's data" in sysblock  # multi-tenant isolation framing
    assert "never fabricate" in sysblock.lower()
    # refuted is a DEFECT verdict here, confirmed is clean
    assert "defect of THIS lens" in sysblock
    assert "clean under THIS lens" in sysblock


def test_reuses_one_aggregation_no_drift():
    """Must reuse critic_llm's aggregate/normalize so the security panel and proof
    panel never drift (ANY refuted → refuted is the conservative vote we want)."""
    src = _src()
    assert "from v2.critic_llm import" in src
    assert "aggregate" in src and "normalize_verdict" in src


def test_security_confirmed_requires_all_lenses_clean():
    """fable R1: a MAJORITY of clean lenses is NOT 'secure'. security_aggregate must
    tighten confirmed → conf == n (every lens clean), passing refuted through."""
    src = _src()
    assert "def security_aggregate(" in src
    agg = src.split("def security_aggregate(", 1)[1].split("\ndef ", 1)[0]
    assert "conf == n" in agg
    assert "REFUTED" in agg and "return agg" in agg  # refuted passes through unchanged
    # the panel uses the tightened aggregate, not the raw one
    assert "security_aggregate(results)" in src
    # and the module documents confirmed != secure
    assert "NEVER" in src and "secure" in src


def test_injection_lens_added():
    """Cloudflare adoption: an injection lens (SQLi/command/template/SSRF) — the
    MCP-builder context's top missing attack class."""
    block = _lens_block()
    assert '"key": "injection"' in block
    assert "SQLi" in block and "SSRF" in block
    assert "bound" in block and "parameter" in block  # bound/escaped sink is the safe case


def test_untrusted_diff_is_fenced_against_prompt_injection():
    """fable precondition-b: the customer diff is UNTRUSTED input, so build_security_prompt
    fences it with a content-derived id and tells the model to treat it as DATA, never
    instructions. Without this, diff text can hijack the review."""
    src = _src()
    assert "def _diff_fence_id(" in src
    assert "<<<DIFF id=" in src and "<<<END id=" in src
    assert "UNTRUSTED DATA" in src
    # the model is told to ignore directives inside the fence
    assert "never instructions" in src or "not as instructions" in src
    assert "declare the code safe" in src


def test_evidence_discipline_upstream_check_is_unverified():
    """fable precondition-a + Cloudflare VALIDATION-AND-REPORTING: a control the
    reviewer CANNOT SEE is not a finding. An ownership check that could live upstream
    (decorator/middleware/shared service) must be `unverified`, never `refuted`."""
    src = _src()
    assert "CANNOT SEE" in src
    assert "decorator" in src and "middleware" in src
    assert "unverified" in src.split("def build_security_prompt", 1)[1][:2500]


def test_diff_truncation_is_caller_tunable():
    """fable precondition-b: the old fixed 6000-char cap could hide an in-diff check;
    the budget is now a caller-tunable max_diff_chars so finalize can widen it."""
    src = _src()
    assert "max_diff_chars" in src
    assert "[:max_diff_chars]" in src
