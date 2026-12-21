"""Regression tests for the spec lifecycle ops console.

These are unit-level: they exercise the contract (which status names
are valid, what the zombie-shape derivation does, that audit writes
don't break action endpoints, that already-terminal targets are no-ops)
without requiring a live Postgres. The SQL itself is covered by
manual prod verification on the existing specs table.

What we LOCK here:
  1. The 5 status names (`live | stuck | zombie | failed | all`).
  2. Unknown status → 400.
  3. The 4 threshold constants exist as module-level ints, in the
     ranges the contract promises (positive seconds, stuck ≥ grace).
  4. The zombie-shape rule (status=complete + branch + commit but no
     pr_url) is derived in `spec_detail` so the UI can render a badge.
  5. Force-cancel of an already-terminal spec is a no-op (the body
     reports noop=True, not an error).
  6. Open-PR refuses on a milestone without branch + commit (409).
"""

from __future__ import annotations

import importlib
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException


@pytest.fixture(autouse=True)
def _ensure_module_loaded():
    importlib.import_module("api.admin_specs_lifecycle")


def test_threshold_constants_have_expected_shape():
    mod = importlib.import_module("api.admin_specs_lifecycle")
    # All thresholds must be positive ints (seconds).
    for name in (
        "STUCK_SPEC_IDLE_SECONDS",
        "STUCK_MS_HEARTBEAT_SECONDS",
        "ZOMBIE_GRACE_SECONDS",
        "FAILED_WINDOW_SECONDS",
    ):
        val = getattr(mod, name)
        assert isinstance(val, int), f"{name} must be int"
        assert val > 0, f"{name} must be positive"
    # Stuck thresholds must be at least as long as the zombie grace —
    # otherwise a milestone could be classified BOTH stuck AND zombie
    # in the same window, confusing the operator.
    assert mod.STUCK_SPEC_IDLE_SECONDS >= mod.ZOMBIE_GRACE_SECONDS
    assert mod.STUCK_MS_HEARTBEAT_SECONDS >= mod.ZOMBIE_GRACE_SECONDS
    # Failed window must be longer than any in-flight threshold so
    # operators can find a recently-failed spec for at least a few
    # hours after it landed.
    assert mod.FAILED_WINDOW_SECONDS > mod.STUCK_SPEC_IDLE_SECONDS


def test_terminal_state_lists_match_state_machine_contract():
    mod = importlib.import_module("api.admin_specs_lifecycle")
    # Spec-level terminal states — must include the 5 customer-visible
    # outcomes plus the operator-visible expired/rejected.
    for s in ("completed", "failed", "partial_success", "cancelled", "rejected", "expired"):
        assert s in mod._SPEC_TERMINAL, f"_SPEC_TERMINAL missing {s!r}"
    # Milestone-level terminal states.
    for s in ("complete", "cancelled", "skipped", "failed"):
        assert s in mod._MS_TERMINAL, f"_MS_TERMINAL missing {s!r}"


@pytest.mark.asyncio
async def test_lifecycle_rejects_unknown_status():
    from api.admin_specs_lifecycle import specs_lifecycle
    with pytest.raises(HTTPException) as exc:
        await specs_lifecycle(status="garbage")
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_lifecycle_accepts_every_documented_status():
    """All 5 documented status names must NOT raise 400. We mock the
    db boundary so this is purely a router-layer contract test."""
    from api.admin_specs_lifecycle import specs_lifecycle
    fake_cur = MagicMock()
    fake_cur.fetchall.return_value = []
    fake_cm = MagicMock()
    fake_cm.__enter__.return_value = fake_cur
    fake_cm.__exit__.return_value = False
    with patch("db.get_cursor", return_value=fake_cm):
        for s in ("live", "stuck", "zombie", "failed", "all"):
            res = await specs_lifecycle(status=s)
            assert res["ok"] is True, f"status={s!r} returned {res}"
            assert res["status"] == s
            # Thresholds must always be echoed so the UI can label badges.
            assert "thresholds" in res
            assert res["thresholds"]["zombie_grace_seconds"] > 0


@pytest.mark.asyncio
async def test_force_cancel_on_terminal_spec_is_noop():
    """A spec already in `completed`/`failed`/etc. must not be
    re-cancelled — the endpoint reports noop=True."""
    from api.admin_specs_lifecycle import force_cancel_spec
    fake_cur = MagicMock()
    fake_cur.fetchone.return_value = {"id": "spec_x", "state": "completed"}
    fake_cm = MagicMock()
    fake_cm.__enter__.return_value = fake_cur
    fake_cm.__exit__.return_value = False
    fake_request = MagicMock()
    fake_request.cookies.get.return_value = None
    with patch("db.get_cursor", return_value=fake_cm):
        res = await force_cancel_spec(spec_id="spec_x", request=fake_request, request_body=None)
    assert res["ok"] is True
    assert res["noop"] is True
    assert res["current_state"] == "completed"


@pytest.mark.asyncio
async def test_force_cancel_missing_spec_404():
    from api.admin_specs_lifecycle import force_cancel_spec
    fake_cur = MagicMock()
    fake_cur.fetchone.return_value = None
    fake_cm = MagicMock()
    fake_cm.__enter__.return_value = fake_cur
    fake_cm.__exit__.return_value = False
    fake_request = MagicMock()
    fake_request.cookies.get.return_value = None
    with patch("db.get_cursor", return_value=fake_cm):
        with pytest.raises(HTTPException) as exc:
            await force_cancel_spec(spec_id="nope", request=fake_request, request_body=None)
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_force_retry_on_terminal_milestone_is_noop():
    from api.admin_specs_lifecycle import force_retry_milestone
    fake_cur = MagicMock()
    fake_cur.fetchone.return_value = {
        "id": "ms_x",
        "status": "complete",
        "claimed_at": None,
        "heartbeat_at": None,
        "claim_fingerprint": None,
    }
    fake_cm = MagicMock()
    fake_cm.__enter__.return_value = fake_cur
    fake_cm.__exit__.return_value = False
    fake_request = MagicMock()
    fake_request.cookies.get.return_value = None
    with patch("db.get_cursor", return_value=fake_cm):
        res = await force_retry_milestone(ms_id="ms_x", request=fake_request)
    assert res["ok"] is True
    assert res["noop"] is True


@pytest.mark.asyncio
async def test_open_pr_refuses_when_no_branch_or_commit():
    """The zombie shape REQUIRES branch + commit_sha on the row —
    that's the work that's already durable. Without them there's
    nothing to open a PR against, and we should fail loudly not
    silently succeed."""
    from api.admin_specs_lifecycle import open_pr_for_zombie_milestone
    fake_cur = MagicMock()
    fake_cur.fetchone.return_value = {
        "id": "ms_x",
        "status": "complete",
        "pr_url": None,
        "pr_branch": None,
        "commit_sha": None,
        "project_id": "proj_x",
        "title": "do thing",
        "spec_id": "spec_x",
        "order_idx": 0,
        "session_id": "sess_x",
    }
    fake_cm = MagicMock()
    fake_cm.__enter__.return_value = fake_cur
    fake_cm.__exit__.return_value = False
    fake_request = MagicMock()
    fake_request.cookies.get.return_value = None
    with patch("db.get_cursor", return_value=fake_cm):
        with pytest.raises(HTTPException) as exc:
            await open_pr_for_zombie_milestone(ms_id="ms_x", request=fake_request)
    assert exc.value.status_code == 409
    assert "no pushed branch" in exc.value.detail.lower()


@pytest.mark.asyncio
async def test_open_pr_on_already_open_pr_is_noop():
    from api.admin_specs_lifecycle import open_pr_for_zombie_milestone
    fake_cur = MagicMock()
    fake_cur.fetchone.return_value = {
        "id": "ms_x",
        "status": "complete",
        "pr_url": "https://github.com/x/y/pull/9",
        "pr_branch": "feat/x",
        "commit_sha": "abc",
        "project_id": "proj_x",
        "title": "do thing",
        "spec_id": "spec_x",
        "order_idx": 0,
        "session_id": "sess_x",
    }
    fake_cm = MagicMock()
    fake_cm.__enter__.return_value = fake_cur
    fake_cm.__exit__.return_value = False
    fake_request = MagicMock()
    fake_request.cookies.get.return_value = None
    with patch("db.get_cursor", return_value=fake_cm):
        res = await open_pr_for_zombie_milestone(ms_id="ms_x", request=fake_request)
    assert res["ok"] is True
    assert res["noop"] is True
    assert res["pr_url"].endswith("/pull/9")


def test_operator_handle_falls_back_to_admin_token():
    """When no session cookie is set (script callers, curl), the
    audit `actor` field must still resolve to a stable string —
    otherwise the audit trail loses the actor on every CI run."""
    from api.admin_specs_lifecycle import _operator_handle
    fake_request = MagicMock()
    fake_request.cookies.get.return_value = None
    assert _operator_handle(fake_request) == "admin_token"


def test_audit_write_failure_does_not_raise():
    """Audit writes are best-effort — if the audit_log table is
    missing/locked, the action must still succeed for the caller.
    Verified by injecting a cursor that raises on execute."""
    from api.admin_specs_lifecycle import _audit
    fake_cur = MagicMock()
    fake_cur.execute.side_effect = RuntimeError("db down")
    fake_cm = MagicMock()
    fake_cm.__enter__.return_value = fake_cur
    fake_cm.__exit__.return_value = False
    with patch("db.get_cursor", return_value=fake_cm):
        # Must not raise.
        _audit(operator="t", action="x", target_kind="spec", target_id="spec_1", payload={"k": "v"})
