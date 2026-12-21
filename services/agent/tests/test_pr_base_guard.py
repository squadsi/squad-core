"""pr_base_guard — empty-repo "no base branch" PR-open guard.

ROOT (prod Example-Academy/superagent, 2026-10-17): a brand-new empty repo's only
branch is the one SquadCode built on, so the resolved default == head → GitHub 422
"No commits between X and X" → "returned no URL" → the zombie sweep retried the
impossible self-PR to the cap and flipped shipped work to `failed`; the customer got
3× "❌ didn't land — send the task again" with NO actionable signal.

Pure helpers loaded by file path (keeps the v2 __init__ chain out under 3.9). The
summary-rendering + check_pr_base async-orchestrator tests import the live modules and
run under CI (3.11).
"""
from __future__ import annotations

import importlib.util
import os
import unittest

_P = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "v2", "orchestration", "pr_base_guard.py",
)
_spec = importlib.util.spec_from_file_location("pr_base_guard", _P)
_g = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_g)


class TestPureHelpers(unittest.TestCase):
    def test_is_self_pr_base_true_only_when_equal_nonempty(self):
        self.assertTrue(_g.is_self_pr_base("squadcode/x", "squadcode/x"))
        self.assertTrue(_g.is_self_pr_base(" main ", "main"))  # stripped
        self.assertFalse(_g.is_self_pr_base("main", "squadcode/x"))
        # Empty base/head must NEVER classify as a self-PR (would mislabel a
        # genuine resolve failure as "no base branch").
        self.assertFalse(_g.is_self_pr_base("", ""))
        self.assertFalse(_g.is_self_pr_base("", "main"))
        self.assertFalse(_g.is_self_pr_base("main", ""))
        self.assertFalse(_g.is_self_pr_base(None, None))

    def test_error_code_roundtrips(self):
        err = _g.no_base_branch_error("Org/repo", "squadcode/20261017-x")
        self.assertIn(_g.NO_BASE_ERR_CODE, err)
        self.assertIn("Org/repo", err)
        self.assertIn("squadcode/20261017-x", err)
        self.assertTrue(_g.err_is_no_base(err))
        # A plain PR failure must NOT be misread as the no-base condition.
        self.assertFalse(_g.err_is_no_base("GitHub PR creation returned no URL"))
        self.assertFalse(_g.err_is_no_base(""))
        self.assertFalse(_g.err_is_no_base(None))

    def test_customer_notice_is_bilingual_honest_actionable(self):
        msg = _g.customer_no_base_notice("Example-Academy/superagent", "squadcode/abc")
        # names the repo + branch, says work is safe, is actionable + bilingual
        self.assertIn("superagent", msg)
        self.assertIn("squadcode/abc", msg)
        self.assertIn("default branch", msg)
        self.assertIn("safe", msg.lower())
        self.assertIn("محفوظ", msg)  # Arabic "safe"
        # Deliberately does NOT assert a commit sha (stamped sha can be ahead of
        # the pushed ref) and does NOT tell the customer to "send the task again".
        self.assertNotIn("send the task again", msg.lower())

    def test_spec_state_forces_partial_only_when_blocked(self):
        # Blocked → partial_success regardless of the otherwise-computed state
        # (never the "already in place" no_changes lie, never clean completed).
        self.assertEqual(
            _g.spec_state_with_no_base_block(True, "no_changes_needed"),
            "partial_success",
        )
        self.assertEqual(
            _g.spec_state_with_no_base_block(True, "completed"),
            "partial_success",
        )
        # Not blocked → unchanged.
        self.assertEqual(
            _g.spec_state_with_no_base_block(False, "completed"), "completed",
        )


class TestSummaryRendering(unittest.TestCase):
    """CI (3.11): the final-summary formatter must render the empty-repo case as
    ONE honest, actionable line per project — never the phantom per-milestone
    "❌ didn't land — send the task again" copy, and never counted as a hard fail."""

    def setUp(self):
        try:
            from v2.orchestration.spec_pipeline import _format_final_summary
        except Exception as e:  # pragma: no cover - 3.9 local import chain
            self.skipTest(f"v2 import unavailable locally: {type(e).__name__}")
        self._fmt = _format_final_summary

    def _pr(self, name, url):
        return {"ok": True, "project_name": name, "pr_url": url,
                "files_changed": ["a.py"], "milestone_id": ""}

    def _no_base(self, name, branch):
        return {"ok": True, "project_name": name, "pr_url": "",
                "branch": branch, "finalize_pr_blocked_no_base": True,
                "pr_open_error": "pr_open: repo has no base branch", "milestone_id": ""}

    def test_cross_project_two_prs_one_no_base_dedupes_and_is_honest(self):
        # The prod shape: 2 real PRs + 3 milestones of ONE empty-repo project.
        out = self._fmt([
            self._pr("New API Management", "https://github.com/O/m/pull/1"),
            self._pr("Backend v1", "https://github.com/O/v/pull/376"),
            self._no_base("AI Agent", "squadcode/20261017-193050-fmqf"),
            self._no_base("AI Agent", "squadcode/20261017-193050-fmqf"),
            self._no_base("AI Agent", "squadcode/20261017-193050-fmqf"),
        ])
        # NEVER the misleading retry copy
        self.assertNotIn("didn't land", out)
        self.assertNotIn("send the task again", out)
        # ONE honest AI Agent line (deduped), not three
        self.assertEqual(out.count("*AI Agent*"), 1)
        self.assertIn("no base branch", out)
        self.assertIn("squadcode/20261017-193050-fmqf", out)
        # Header is honest: partly done, PRs ready + base-branch pending — not "✅ Done"
        self.assertIn("Partly done", out)
        self.assertIn("base branch", out)

    def test_single_project_empty_repo_no_pr_header(self):
        out = self._fmt([self._no_base("AI Agent", "squadcode/abc")])
        self.assertNotIn("didn't land", out)
        self.assertNotIn("no pull request was opened", out)  # not the scary fail copy
        self.assertIn("no base branch", out)


class TestCheckPrBase(unittest.TestCase):
    """The async base resolver: classify `blocked` ONLY from a fresh read, after a
    find-first rules out an already-open PR, and NEVER on a network blip (fable trap 4)."""

    def _run(self, *, resolves, existing=None, find_raises=None):
        """Exec the guard with a fake pr_lifecycle.pr injected. `resolves` is the list
        of default-branch values returned by successive resolve_default_branch calls."""
        import asyncio
        import sys
        import types

        calls = {"resolve": 0, "invalidated": 0}

        class PRLookupNetworkError(Exception):
            pass

        class _Ref:
            def __init__(self, url):
                self.url = url

        async def resolve_default_branch(repo, token):
            i = min(calls["resolve"], len(resolves) - 1)
            calls["resolve"] += 1
            return resolves[i]

        def invalidate_default_branch(repo):
            calls["invalidated"] += 1

        async def _find_open_pr(repo, branch, token):
            if find_raises:
                raise find_raises
            return _Ref(existing) if existing else None

        fake = types.ModuleType("pr_lifecycle.pr")
        fake.resolve_default_branch = resolve_default_branch
        fake.invalidate_default_branch = invalidate_default_branch
        fake._find_open_pr = _find_open_pr
        fake.PRLookupNetworkError = PRLookupNetworkError
        pkg = types.ModuleType("pr_lifecycle")
        pkg.pr = fake
        _saved = {k: sys.modules.get(k) for k in ("pr_lifecycle", "pr_lifecycle.pr")}
        sys.modules["pr_lifecycle"] = pkg
        sys.modules["pr_lifecycle.pr"] = fake
        try:
            return asyncio.run(
                _g.check_pr_base("Org/repo", "squadcode/x", "tok")
            ), calls
        finally:
            for k, v in _saved.items():
                if v is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = v

    def test_distinct_base_not_blocked_no_extra_read(self):
        res, calls = self._run(resolves=["main"])
        self.assertFalse(res["blocked"])
        self.assertEqual(res["base"], "main")
        self.assertEqual(calls["invalidated"], 0)  # only the base!=head fast path

    def test_cache_stale_fresh_read_clears_block(self):
        # cached read says self-PR, but a LIVE read shows a real base → not blocked.
        res, calls = self._run(resolves=["squadcode/x", "main"])
        self.assertFalse(res["blocked"])
        self.assertEqual(res["base"], "main")
        self.assertEqual(calls["invalidated"], 1)

    def test_self_pr_both_reads_no_open_pr_is_blocked(self):
        res, _ = self._run(resolves=["squadcode/x", "squadcode/x"])
        self.assertTrue(res["blocked"])

    def test_existing_open_pr_wins_over_block(self):
        res, _ = self._run(
            resolves=["squadcode/x", "squadcode/x"],
            existing="https://github.com/Org/repo/pull/9",
        )
        self.assertFalse(res["blocked"])
        self.assertEqual(res["existing_pr_url"], "https://github.com/Org/repo/pull/9")

    def test_network_error_falls_through(self):
        import asyncio
        import sys
        import types

        class PRLookupNetworkError(Exception):
            pass

        async def resolve_default_branch(repo, token):
            return "squadcode/x"

        def invalidate_default_branch(repo):
            return None

        async def _find_open_pr(repo, branch, token):
            raise PRLookupNetworkError("boom")

        fake = types.ModuleType("pr_lifecycle.pr")
        fake.resolve_default_branch = resolve_default_branch
        fake.invalidate_default_branch = invalidate_default_branch
        fake._find_open_pr = _find_open_pr
        fake.PRLookupNetworkError = PRLookupNetworkError
        pkg = types.ModuleType("pr_lifecycle")
        pkg.pr = fake
        _saved = {k: sys.modules.get(k) for k in ("pr_lifecycle", "pr_lifecycle.pr")}
        sys.modules["pr_lifecycle"] = pkg
        sys.modules["pr_lifecycle.pr"] = fake
        try:
            res = asyncio.run(
                _g.check_pr_base("Org/repo", "squadcode/x", "tok")
            )
        finally:
            for k, v in _saved.items():
                if v is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = v
        self.assertFalse(res["blocked"])  # network doubt → never blocked


class TestBlockedNoticeDedupe(unittest.TestCase):
    """CI (3.11): the one-time customer notice must SEND on the first finalize and be
    suppressed on re-entry — via a WHERE-guarded claim (rowcount), NOT a RETURNING read
    of the just-set flag (which is always post-update → would suppress EVERY send)."""

    def _run(self, claim_rowcount):
        import asyncio
        try:
            import db as _db
            from v2.orchestration import spec_pipeline_v2 as _v2
        except Exception as e:  # pragma: no cover - 3.9 local import chain
            self.skipTest(f"v2 import unavailable locally: {type(e).__name__}")

        class _Cur:
            def __init__(self):
                self.rowcount = -1
            def execute(self, sql, params=None):
                # The claim UPDATE is the one guarded on the dedupe bit.
                if "no_base_notice_sent" in sql and "<>" in sql:
                    self.rowcount = claim_rowcount
                else:
                    self.rowcount = 1
            def fetchone(self):
                return None

        class _Ctx:
            def __enter__(self_):
                return _Cur()
            def __exit__(self_, *a):
                return False

        sent = []

        async def _fake_send(wa_send, phone, text, channel, chat_id):
            sent.append(text)

        _saved_gc = _db.get_cursor
        _saved_send = _v2._safe_send
        _db.get_cursor = lambda: _Ctx()
        _v2._safe_send = _fake_send
        try:
            asyncio.run(
                _v2._mark_finalize_pr_blocked_no_base(
                    last_ms={"milestone_id": "ms_1", "commit_sha": "abc123"},
                    project={"name": "AI Agent"},
                    project_id="proj_1",
                    branch="squadcode/x",
                    commit_sha="abc123",
                    all_ms_results=[],
                    wa_send=lambda *a, **k: None,
                    phone="+1", channel="wa", chat_id="c1",
                )
            )
        finally:
            _db.get_cursor = _saved_gc
            _v2._safe_send = _saved_send
        return sent

    def test_first_finalize_sends_notice(self):
        sent = self._run(claim_rowcount=1)
        self.assertEqual(len(sent), 1)
        self.assertIn("no base branch", sent[0])

    def test_reentry_does_not_resend(self):
        sent = self._run(claim_rowcount=0)
        self.assertEqual(len(sent), 0)


if __name__ == "__main__":
    unittest.main()
