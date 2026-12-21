"""Evidence-based deterministic coverage credit (2026-06-18).

Root cause it fixes: discovery splits one code path into fine-grained gaps
("create nationalId" + "update nationalId when email exists"); the model
implements both in ONE todo but writes a coverage[] entry for only the
first → the second reads uncovered → spec hard-fails in prod (sid 964b7d9e).

The credit pass deterministically credits an uncovered gap when a todo that
covers a SIBLING gap on the same code path implements it too, proven by:
  (1) evidence ⊆ : gap's files are a subset of the covering todo's files
  (2) token affinity : shares a distinctive token (minus infra filler)
  (3) status : both needs-work (missing/partial/broken)
Shadow by default; ON → removes credited gaps.
"""
from __future__ import annotations

from v2.validators.spec_contract import (
    _evidence_auto_credit,
    _norm_evidence,
    validate_spec_contract,
)

# ── _norm_evidence ───────────────────────────────────────────────────

def test_norm_evidence_collapses_slashes_trims_preserves_case():
    out = _norm_evidence(["/p/repo//User.cs/", "p/repo/SignupController.cs"])
    assert out == frozenset({"p/repo/User.cs", "p/repo/SignupController.cs"})
    # case preserved — User.cs != user.cs
    assert "p/repo/User.cs" in out
    assert _norm_evidence([]) == frozenset()
    assert _norm_evidence([None, 123, ""]) == frozenset()  # junk dropped


# ── _evidence_auto_credit: the 3 guards ──────────────────────────────

def _gap(name, status="partial", evidence=None, notes=""):
    return {"component": name, "status": status,
            "evidence": evidence or [], "notes": notes}


def test_subset_plus_token_affinity_credits():
    """THE nationalId case: update-gap's evidence ⊆ create-gap's evidence,
    shares the 'nationalid' token → credited."""
    uncovered = [_gap("Update nationalId when email exists",
                      evidence=["acct/api/SignupController.cs"])]
    covered = [(_gap("Create nationalId for new user",
                     evidence=["acct/api/SignupController.cs", "acct/api/User.cs"]),
                "add nationalId on signup")]
    credited = _evidence_auto_credit(uncovered, covered)
    assert credited == {"Update nationalId when email exists": "add nationalId on signup"}


def test_empty_evidence_never_credits():
    """∅ ⊆ X is vacuously true — must be explicitly blocked."""
    uncovered = [_gap("Update nationalId", evidence=[])]
    covered = [(_gap("Create nationalId", evidence=["a/b/X.cs"]), "t1")]
    assert _evidence_auto_credit(uncovered, covered) == {}


def test_infra_filler_only_overlap_rejected():
    """SignupController vs RateLimitController share only 'controller'
    (infra filler) + a file — must NOT credit (different change)."""
    uncovered = [_gap("Add rate limiting to signup",
                      evidence=["acct/api/SignupController.cs"])]
    covered = [(_gap("Create nationalId for new user",
                     evidence=["acct/api/SignupController.cs", "acct/api/User.cs"]),
                "add nationalId")]
    # evidence ⊆ holds, but the only shared token would be 'controller'
    # (filtered) → no affinity → no credit.
    assert _evidence_auto_credit(uncovered, covered) == {}


def test_disjoint_evidence_rejected():
    uncovered = [_gap("Update nationalId", evidence=["x/y/Other.cs"])]
    covered = [(_gap("Create nationalId", evidence=["a/b/User.cs"]), "t1")]
    assert _evidence_auto_credit(uncovered, covered) == {}


def test_complete_sibling_never_lends_credit():
    """A `complete` covered gap can't lend coverage to an uncovered one."""
    uncovered = [_gap("Update nationalId", status="partial",
                      evidence=["a/b/User.cs"])]
    covered = [(_gap("Create nationalId", status="complete",
                     evidence=["a/b/User.cs", "a/b/More.cs"]), "t1")]
    assert _evidence_auto_credit(uncovered, covered) == {}


def test_complete_uncovered_never_credited():
    uncovered = [_gap("Update nationalId", status="complete",
                      evidence=["a/b/User.cs"])]
    covered = [(_gap("Create nationalId", status="partial",
                     evidence=["a/b/User.cs", "a/b/More.cs"]), "t1")]
    assert _evidence_auto_credit(uncovered, covered) == {}


# ── end-to-end through validate_spec_contract: shadow vs enforce ──────

def _spec_and_inv():
    """1 todo covering only gap A; gap B (sibling, same file subset, shares
    'nationalid') has NO coverage entry → would be uncovered."""
    spec = {
        "todos": [{"title": "add nationalId on signup", "edit_project_ids": ["p1"]}],
        "coverage": [
            {"component": "Create nationalId for new user",
             "addressed_by_todo": "add nationalId on signup"},
        ],
    }
    inv = [
        {"component": "Create nationalId for new user", "status": "missing",
         "evidence": ["p1/api/SignupController.cs", "p1/api/User.cs"]},
        {"component": "Update nationalId when email exists", "status": "partial",
         "evidence": ["p1/api/SignupController.cs"]},
    ]
    return spec, inv


def test_enforce_removes_credited_gap(monkeypatch):
    spec, inv = _spec_and_inv()
    out = validate_spec_contract(spec_parsed=spec, inventory=inv,
                                 affected_project_ids=["p1"])
    blocks = [v for v in out if v.code == "INVENTORY_GAPS_PARTIALLY_COVERED"]
    # ON → gap B credited + removed → no under-coverage block at all
    assert blocks == []


def test_enforce_still_blocks_genuinely_uncovered(monkeypatch):
    """A gap with disjoint evidence + no token affinity is NOT credited even
    when enforcing — real under-coverage still blocks."""
    spec = {
        "todos": [{"title": "add nationalId", "edit_project_ids": ["p1"]}],
        "coverage": [{"component": "Create nationalId",
                      "addressed_by_todo": "add nationalId"}],
    }
    inv = [
        {"component": "Create nationalId", "status": "missing",
         "evidence": ["p1/api/SignupController.cs"]},
        {"component": "Add audit logging", "status": "missing",
         "evidence": ["p1/api/AuditService.cs"]},  # disjoint, different work
    ]
    out = validate_spec_contract(spec_parsed=spec, inventory=inv,
                                 affected_project_ids=["p1"])
    blocks = [v for v in out if v.code == "INVENTORY_GAPS_PARTIALLY_COVERED"]
    assert len(blocks) == 1
    assert "Add audit logging" in str(blocks[0].details["uncovered_components"])
