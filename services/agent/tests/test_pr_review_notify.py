"""Tests for pr_review_notify — ping a reviewer (or super-admin fallback) with the
PR when a non-technical requester's spec finishes.

Pins the pure helpers + the end-to-end notify (fake wa_send / get_spec / get_user
/ targets) + the finalize wiring invariant. No DB, no network.
"""
from __future__ import annotations

import asyncio
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from v2.orchestration import pr_review_notify as prn  # noqa: E402


# ── pure helpers ──────────────────────────────────────────────────────────
def test_non_technical_gate():
    assert prn.requester_is_non_technical("owner") is True
    assert prn.requester_is_non_technical("tech_support") is True
    assert prn.requester_is_non_technical(None) is True          # unknown → treat as business
    assert prn.requester_is_non_technical("reviewer") is False
    assert prn.requester_is_non_technical("super_admin") is False


def test_prs_by_project_dedupes():
    rows = [
        {"pr_url": "https://x/1", "project_id": "p1"},
        {"pr_url": "https://x/1", "project_id": "p1"},   # dup
        {"pr_url": "https://x/2", "project_id": "p2"},
        {"pr_url": "", "project_id": "p3"},               # no pr
        {"no_pr": True},
    ]
    assert prn.prs_by_project(rows) == {"p1": ["https://x/1"], "p2": ["https://x/2"]}


def test_recipients_prefers_project_reviewers_else_superadmin():
    targets = [
        {"phone": "p1", "role": "reviewer", "reason": "project_reviewer"},
        {"phone": "s1", "role": "super_admin", "reason": "global_oversight"},
    ]
    r = prn.recipients_for(targets)
    assert [t["phone"] for t in r] == ["p1"]              # project reviewer wins

    no_reviewer = [
        {"phone": "s1", "role": "super_admin", "reason": "global_oversight"},
        {"phone": "sr", "role": "senior_reviewer", "reason": "workspace_oversight"},
    ]
    r2 = prn.recipients_for(no_reviewer)
    assert {t["phone"] for t in r2} == {"s1", "sr"}        # fallback to super/senior


def test_build_message_has_links_and_requester():
    m = prn.build_review_message(["https://x/9"], project_name="Auth", requester_name="Alex", ref_code="AB12")
    assert "https://x/9" in m and "Auth" in m and "Alex" in m and "AB12" in m


# ── end-to-end notify (fakes) ─────────────────────────────────────────────
def _run(coro):
    return asyncio.run(coro)


def test_notify_skips_technical_requester(monkeypatch):
    import identity.resolver as res
    monkeypatch.setattr(res, "get_user", lambda ph: {"role": "senior_reviewer"})
    calls = []

    async def fake_wa(phone, message, *a, **k):
        calls.append(phone)

    n = _run(prn.notify_reviewers(
        spec_id="spec_1",
        ms_rows=[{"pr_url": "https://x/1", "project_id": "p1"}],
        projects={}, wa_send=fake_wa,
        get_spec=lambda sid: {"tenant_id": "t", "workspace_id": "w", "phone": "+dev"},
    ))
    assert n == 0 and calls == []


def test_notify_noop_without_pr(monkeypatch):
    n = _run(prn.notify_reviewers(spec_id="s", ms_rows=[{"no_pr": 1}], get_spec=lambda s: {"phone": "+o"}))
    assert n == 0


def test_kill_switch(monkeypatch):
    n = _run(prn.notify_reviewers(spec_id="s", ms_rows=[{"pr_url": "u", "project_id": "p"}]))
    assert n == 0


# ── wiring invariant ──────────────────────────────────────────────────────
def test_wired_into_finalize():
    p = os.path.join(os.path.dirname(__file__), "..", "v2", "orchestration", "spec_pipeline_v2.py")
    src = open(p, encoding="utf-8").read()
    # 2026-11-02: finalize calls it through pr_ready_early.finalize_notify (PRs
    # already announced at creation are not announced again).
    assert "pr_ready_early" in src and "finalize_notify(" in src
    import inspect

    from v2.orchestration import pr_ready_early as pre
    assert "notify_reviewers" in inspect.getsource(pre.finalize_notify)
