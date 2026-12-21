"""2026-07-23 incident: autoprotect made squadcode/contract-compliance a REQUIRED
check, so any PR without that status (human devs' PRs, pre-feature PRs) hung
forever. The seed sweep posts a default-pass on ungoverned HUMAN PRs only —
never a Squad branch, never overwriting a real verdict.
"""
import datetime as dt

import pytest

from v2.contracts import compliance_seed as cs


class TestShouldSeedPass:
    def test_human_branch_no_status_seeds(self):
        assert cs.should_seed_pass("fix/scorm-course", None) is True
        assert cs.should_seed_pass("feature-x", "") is True

    def test_squad_branch_never_seeded(self):
        # finalize owns the Squad branch's verdict — never race/mask it
        assert cs.should_seed_pass("squadcode/20260722-otp", None) is False

    def test_existing_status_never_overwritten(self):
        for state in ("failure", "success", "pending", "error"):
            assert cs.should_seed_pass("fix/x", state) is False

    def test_empty_ref_is_skipped(self):
        assert cs.should_seed_pass("", None) is False

    def test_real_red_is_preserved(self):
        # the exact OTP failure PR (Squad branch + failure) — doubly protected
        assert cs.should_seed_pass("squadcode/otp", "failure") is False


@pytest.mark.asyncio()
async def test_seed_repo_posts_only_missing_human_prs(monkeypatch):
    """seed_repo posts success for a human PR with no status, skips a Squad PR
    and a PR that already has a failure — driven through a fake httpx client.
    (sq-gate-recheck 2026-11-18: the Squad head is handed to head_moved — a re-run, no post here.)"""
    posted = []
    from v2.contracts import head_moved as _hm
    handed = []
    monkeypatch.setattr(_hm, "schedule", lambda coro: (handed.append(coro), coro.close()))

    class _Resp:
        def __init__(self, code, payload):
            self.status_code = code
            self._p = payload

        def json(self):
            return self._p

    class _Client:
        async def get(self, url, headers=None, params=None):
            assert "/protection" not in url                # never the protection API
            if url.endswith("/branches/main"):
                return _Resp(200, {"protection": {"required_status_checks": {
                    "contexts": [cs.CONTEXT]}}})
            if url.endswith("/pulls"):
                return _Resp(200, [
                    {"head": {"ref": "fix/human", "sha": "sha_human"}},
                    {"head": {"ref": "squadcode/otp", "sha": "sha_squad"}},
                    {"head": {"ref": "fix/broken", "sha": "sha_red"}},
                ])
            if "/commits/sha_human/status" in url:
                return _Resp(200, {"statuses": []})          # missing → seed
            if "/commits/sha_squad/status" in url:
                return _Resp(200, {"statuses": []})          # missing but Squad → skip
            if "/commits/sha_red/status" in url:
                return _Resp(200, {"statuses": [
                    {"context": cs.CONTEXT, "state": "failure"}]})  # red → keep
            return _Resp(404, {})

        async def post(self, url, headers=None, json=None):
            posted.append((url, json["state"]))
            return _Resp(201, {})

    n = await cs.seed_repo(_Client(), "Owner/Repo", "tok", "main")
    assert n == 1
    assert len(posted) == 1
    assert "sha_human" in posted[0][0] and posted[0][1] == "success"
    assert len(handed) == 1


class TestShouldBackfillSquad:
    """2026-07-24 incident: b2bService #18 — a multi-repo spec posted the verdict
    to its other repos but MISSED this one, so the required check sat "waiting for
    status to be reported" for 3 days. Backfill fail-closes a stranded Squad PR."""

    def test_stranded_squad_pr_past_grace_backfills(self):
        assert cs.should_backfill_squad("squadcode/20260721-otp", None, 200.0) is True
        assert cs.should_backfill_squad("squadcode/otp", "", 91.0) is True

    def test_fresh_squad_pr_within_grace_left_to_finalize(self):
        # a live spec owns its PR (pending-first posts in seconds) — don't race it
        assert cs.should_backfill_squad("squadcode/otp", None, 5.0) is False
        assert cs.should_backfill_squad("squadcode/otp", None, 89.9) is False

    def test_human_branch_is_not_backfilled(self):
        # human PRs are handled by should_seed_pass (success), never fail-closed
        assert cs.should_backfill_squad("fix/human", None, 9999.0) is False

    def test_never_overwrites_an_existing_verdict(self):
        for state in ("pending", "success", "failure", "error"):
            assert cs.should_backfill_squad("squadcode/otp", state, 9999.0) is False

    def test_backfill_is_never_success(self):
        # the whole point: fail-closed. There is no code path that seeds green on
        # a Squad branch — should_seed_pass already refuses it.
        assert cs.should_seed_pass("squadcode/otp", None) is False


@pytest.mark.asyncio()
async def test_seed_repo_skips_unprotected_repo(monkeypatch):
    """A repo where contract-compliance is NOT required → seed nothing (don't
    spam statuses where the check doesn't gate merges)."""
    class _Resp:
        status_code = 200

        def json(self):
            return []                # contexts list without our check

    class _Client:
        async def get(self, *a, **k):
            return _Resp()

        async def post(self, *a, **k):
            raise AssertionError("must not post on an unprotected repo")

    assert await cs.seed_repo(_Client(), "Owner/Repo", "tok", "main") == 0
