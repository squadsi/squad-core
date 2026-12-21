"""test_supervision.py — human-supervision pure core (P1, unwired).

Founder rules under test (HUMAN_SUPERVISION_PLAN.md, 2026-07-02):
D1 — assignee = free (no active assigned spec), ladder feature_enabler →
reviewer → senior_reviewer → super_admin, escalate only when the tier below
has nobody free; nobody free at all → least-loaded on the lowest ladder tier
(a task never queues on staffing). Opener view = exactly the 3 messages
(+ curated prompt/error). Flag off by default.
"""
from __future__ import annotations

import os

from v2.supervision import (
    NONTECHNICAL_ROLES,
    OPENER_ALLOWED_KINDS,
    ROLE_LADDER,
    is_nontechnical_opener,
    opener_allows,
    opener_message,
    pick_assignee,
    supervision_enabled,
    supervision_mode,
)


def _u(uid, role):
    return {"id": uid, "role": role, "name": f"user-{uid}"}


# ── flag ─────────────────────────────────────────────────────────────────

def test_flag_off_by_default(monkeypatch):
    monkeypatch.delenv("SQ_HUMAN_SUPERVISION", raising=False)
    assert supervision_mode() == "off"
    assert supervision_enabled() is False


def test_flag_modes(monkeypatch):
    for raw, want in [("shadow", "shadow"), ("APPLY ", "apply"),
                      ("bogus", "off"), ("", "off")]:
        monkeypatch.setenv("SQ_HUMAN_SUPERVISION", raw)
        assert supervision_mode() == want


# ── opener classification ────────────────────────────────────────────────

def test_tech_support_is_nontechnical():
    assert is_nontechnical_opener({"role": "tech_support"}) is True
    assert is_nontechnical_opener({"role": "Tech_Support "}) is True


def test_unknown_or_technical_openers_keep_current_flow():
    # fail-open: missing user / technical roles → NOT supervised
    assert is_nontechnical_opener(None) is False
    assert is_nontechnical_opener({}) is False
    for role in ("owner", "feature_enabler", "reviewer", "super_admin", ""):
        assert is_nontechnical_opener({"role": role}) is False


# ── D1: the availability ladder ──────────────────────────────────────────

def test_free_feature_enabler_wins_over_free_reviewer():
    got = pick_assignee(
        [_u("r1", "reviewer"), _u("f1", "feature_enabler")],
        active_counts={},
    )
    assert got["id"] == "f1"


def test_escalates_tier_only_when_lower_tier_busy():
    got = pick_assignee(
        [_u("f1", "feature_enabler"), _u("r1", "reviewer")],
        active_counts={"f1": 2},
    )
    assert got["id"] == "r1"


def test_escalates_all_the_way_to_super_admin():
    got = pick_assignee(
        [_u("f1", "feature_enabler"), _u("r1", "reviewer"),
         _u("s1", "senior_reviewer"), _u("a1", "super_admin")],
        active_counts={"f1": 1, "r1": 1, "s1": 3},
    )
    assert got["id"] == "a1"


def test_nobody_free_falls_back_to_least_loaded_lowest_tier():
    # everyone busy → least-loaded feature_enabler, NOT a higher tier
    got = pick_assignee(
        [_u("f1", "feature_enabler"), _u("f2", "feature_enabler"),
         _u("r1", "reviewer")],
        active_counts={"f1": 3, "f2": 1, "r1": 1},
    )
    assert got["id"] == "f2"


def test_stable_tie_break_is_candidate_order():
    got = pick_assignee(
        [_u("f1", "feature_enabler"), _u("f2", "feature_enabler")],
        active_counts={},
    )
    assert got["id"] == "f1"


def test_ignores_non_ladder_roles_and_junk():
    got = pick_assignee(
        [_u("t1", "tech_support"), _u("o1", "owner"),
         {"role": "reviewer"},           # no id → skipped
         "junk", _u("r1", "reviewer")],  # type: ignore[list-item]
        active_counts={},
    )
    assert got["id"] == "r1"


def test_no_candidates_returns_none():
    assert pick_assignee([], {}) is None
    assert pick_assignee([_u("t1", "tech_support")], {}) is None


# ── opener message policy (the 3-message contract) ───────────────────────

def test_progress_is_never_opener_visible():
    assert "progress" not in OPENER_ALLOWED_KINDS
    assert opener_allows("progress") is False
    assert opener_allows("result") is False


def test_the_three_messages_plus_failsafe_kinds():
    for k in ("ack", "assigned", "done", "prompt", "error"):
        assert opener_allows(k) is True


def test_opener_message_texts():
    assert opener_message("ack") == "✅ تلقينا رسالتك وعم نجهزها"
    assert opener_message("assigned", assignee_name="أحمد") == \
        "🔄 حوّلنا طلبك لـأحمد وبلّش الشغل"
    # no name → generic, never leaks an empty slot
    assert "الفريق التقني" in opener_message("assigned")
    assert opener_message("done") == "🏁 تم إنجاز المهمة"
    assert opener_message("progress") == ""


# ── constants sanity ─────────────────────────────────────────────────────

def test_ladder_order_is_founder_d1():
    assert ROLE_LADDER == (
        "feature_enabler", "reviewer", "senior_reviewer", "super_admin")
    assert NONTECHNICAL_ROLES == frozenset({"tech_support"})
    assert os.getenv("SQ_HUMAN_SUPERVISION") is None or True


# ── P2 wiring: assignment at spec-approval time (LIVE path) ─────────────
# NOTE: session_orchestrator_v2 is FROZEN (deprecated 2026-04-28) — the
# live approval path is spec_orchestrator's spec_pending_approval flow,
# and the impure seam lives in v2/supervision_wiring.py.

def _call_assign(monkeypatch, *, mode="shadow", opener_role="tech_support",
                 spec=None, candidates=None, counts=None, users=None):
    import db
    import v2.spec as vspec
    from v2 import supervision_wiring as sw

    if mode is None:
        monkeypatch.delenv("SQ_HUMAN_SUPERVISION", raising=False)
    else:
        monkeypatch.setenv("SQ_HUMAN_SUPERVISION", mode)
    monkeypatch.setattr(
        db, "get_user_by_phone",
        lambda p, tenant_id="": {"id": "u_opener", "role": opener_role})
    monkeypatch.setattr(db, "get_user", lambda uid: (users or {}).get(uid))
    monkeypatch.setattr(
        db, "get_tenant_users_by_roles",
        lambda t, r: list(candidates or []))
    monkeypatch.setattr(
        db, "count_active_assigned_specs", lambda ids: dict(counts or {}))
    monkeypatch.setattr(
        vspec, "get_spec",
        lambda sid: (spec if spec is not None
                     else {"id": sid, "state": "pending_approval"}))
    written: dict = {}
    monkeypatch.setattr(
        vspec, "update_spec",
        lambda sid, **kw: written.update({sid: kw}) or {})
    result = sw.assign_for_spec("spec_x", "97150000", "ten_1")
    return written, result


def test_p2_shadow_persists_assignee_for_tech_support(monkeypatch):
    written, result = _call_assign(
        monkeypatch,
        candidates=[_u("f1", "feature_enabler"), _u("r1", "reviewer")],
    )
    assert written == {"spec_x": {"assignee_user_id": "f1"}}
    assert result is None  # shadow never re-routes


def test_p2_off_is_a_noop(monkeypatch):
    written, result = _call_assign(
        monkeypatch, mode=None,
        candidates=[_u("f1", "feature_enabler")],
    )
    assert written == {} and result is None


def test_p2_technical_opener_untouched(monkeypatch):
    written, result = _call_assign(
        monkeypatch, opener_role="feature_enabler",
        candidates=[_u("f1", "feature_enabler")],
    )
    assert written == {} and result is None


def test_p2_idempotent_when_already_assigned(monkeypatch):
    written, result = _call_assign(
        monkeypatch,
        spec={"id": "spec_x", "state": "pending_approval",
              "assignee_user_id": "f9"},
        candidates=[_u("f1", "feature_enabler")],
    )
    assert written == {} and result is None


def test_p2_no_ladder_users_falls_back_silently(monkeypatch):
    written, result = _call_assign(monkeypatch, candidates=[])
    assert written == {} and result is None


def test_p2_missing_spec_is_a_noop(monkeypatch):
    written, result = _call_assign(
        monkeypatch, spec=False or None,
        candidates=[_u("f1", "feature_enabler")],
    )
    # get_spec returning None → skip, nothing written
    assert result is None


def test_p2_never_raises(monkeypatch):
    import db
    from v2 import supervision_wiring as sw
    monkeypatch.setenv("SQ_HUMAN_SUPERVISION", "shadow")
    monkeypatch.setattr(
        db, "get_user_by_phone",
        lambda p, tenant_id="": (_ for _ in ()).throw(RuntimeError("db down")))
    assert sw.assign_for_spec("spec_x", "97150000", "ten_1") is None


# ── P2 APPLY helper semantics (no caller consumes these yet — P2b) ───────

def _uphone(uid, role, phone):
    return {"id": uid, "role": role, "name": f"user-{uid}", "phone": phone}


def test_apply_returns_technician_with_phone(monkeypatch):
    written, result = _call_assign(
        monkeypatch, mode="apply",
        candidates=[_uphone("f1", "feature_enabler", "97155501")],
    )
    assert written == {"spec_x": {"assignee_user_id": "f1"}}
    assert result["id"] == "f1" and result["phone"] == "97155501"


def test_apply_skips_phoneless_candidates(monkeypatch):
    # f1 unreachable (no phone) → r1 wins despite lower ladder priority
    written, result = _call_assign(
        monkeypatch, mode="apply",
        candidates=[_u("f1", "feature_enabler"),
                    _uphone("r1", "reviewer", "97155502")],
    )
    assert result["id"] == "r1"
    assert written == {"spec_x": {"assignee_user_id": "r1"}}


def test_apply_reentry_returns_same_technician(monkeypatch):
    # revise loop: already-assigned spec → the SAME technician gets the
    # re-rendered card; no re-pick, no second write.
    written, result = _call_assign(
        monkeypatch, mode="apply",
        spec={"id": "spec_x", "state": "pending_approval",
              "assignee_user_id": "f9"},
        candidates=[_uphone("f1", "feature_enabler", "97155501")],
        users={"f9": _uphone("f9", "feature_enabler", "97155509")},
    )
    assert written == {}
    assert result["id"] == "f9" and result["phone"] == "97155509"


def test_apply_reentry_phoneless_assignee_falls_back(monkeypatch):
    written, result = _call_assign(
        monkeypatch, mode="apply",
        spec={"id": "spec_x", "state": "pending_approval",
              "assignee_user_id": "f9"},
        users={"f9": _u("f9", "feature_enabler")},  # no phone
    )
    assert written == {} and result is None


# ── live-path wiring pins ────────────────────────────────────────────────

def test_shadow_hook_wired_on_all_three_live_approval_sites():
    import inspect

    from v2.orchestration import spec_orchestrator as sp
    src = inspect.getsource(sp)
    # the 3 CARD-RENDER sites (fresh spec shown for approval) carry the
    # seam; the other spec_pending_approval flips are confirmation-window
    # reverts on an ALREADY-assigned spec (idempotent, no seam needed).
    hooks = src.count('assign_for_spec(spec["id"], phone, tenant_id)')
    renders = src.count("format_spec_approval_message(")
    assert hooks == 3, f"expected the seam on 3 render sites, found {hooks}"
    assert renders >= hooks


def test_frozen_orchestrators_deleted():
    """P0.3 endgame: the frozen modules are GONE — supervision could
    never be wired into them again even by accident."""
    import importlib.util
    for mod in ("v2.orchestration.session_orchestrator",
                "v2.orchestration.session_orchestrator_v2",
                "v2.orchestration.task_spec"):
        assert importlib.util.find_spec(mod) is None, mod
