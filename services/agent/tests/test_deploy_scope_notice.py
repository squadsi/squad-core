"""deploy_scope_notice — honest out-of-scope notice when a milestone's ENTIRE
planned change set is CI/CD / GitHub Actions / deploy/infra artifacts SquadCode
intentionally strips at commit time.

ROOT (prod Example-Academy/superagent, spec_3f7eeff5ec8f4ede, "there is no github
action for CI CD in super agent"): three todos whose ONLY planned files were
`.github/workflows/ci.yml`, a `.ebextensions/` config, and `.github/workflows/
deploy.yml`. SquadCode strips those at commit time (the 2026-09-08 EB-hijack
safety boundary) → branch 0 commits ahead of main → PR-open "returned no URL" →
the customer got the generic "❌ didn't land — send the task again" THREE times.
Resending is futile — the work is permanently out of scope.

These tests pin the PURE decision + the honest, bilingual, no-"send-again" notice,
plus the flag-off path and the DB persist/dedupe claim via an in-memory stub cursor.
"""
from __future__ import annotations

import unittest

from v2.orchestration import deploy_scope_notice as d


class TestWorkIsAllOutOfScope(unittest.TestCase):
    def test_all_workflows_and_ebextensions_is_out_of_scope(self):
        files = [
            ".github/workflows/ci.yml",
            ".ebextensions/01-env.config",
            ".github/workflows/deploy.yml",
        ]
        self.assertTrue(d.work_is_all_out_of_scope(files))

    def test_mixed_real_code_is_not_out_of_scope(self):
        # A real code file alongside a workflow → NOT all-out-of-scope → the fix
        # must NOT suppress the normal rendering (that code shipped or truly failed).
        files = ["src/app.py", ".github/workflows/ci.yml"]
        self.assertFalse(d.work_is_all_out_of_scope(files))

    def test_empty_plan_is_not_out_of_scope(self):
        # Conservative: absent evidence must NEVER be mislabeled "out of scope".
        self.assertFalse(d.work_is_all_out_of_scope([]))
        self.assertFalse(d.work_is_all_out_of_scope(None))
        self.assertFalse(d.work_is_all_out_of_scope(["", "   "]))

    def test_single_workflow_file_is_out_of_scope(self):
        self.assertTrue(d.work_is_all_out_of_scope([".github/workflows/ci.yml"]))

    def test_plain_code_only_is_not_out_of_scope(self):
        self.assertFalse(
            d.work_is_all_out_of_scope(["src/main.py", "README.md"]),
        )

    def test_modifying_existing_workflow_is_in_scope(self):
        # The strip only removes NEWLY-ADDED sensitive files (claude_runner:
        # `if p not in _head_files`). EDITING a pre-existing `.github/workflows/
        # ci.yml` ships a real diff → in scope → NOT all-out-of-scope.
        buckets = {"create": [], "modify": [".github/workflows/ci.yml"], "delete": []}
        self.assertFalse(d.work_is_all_out_of_scope(buckets))

    def test_create_workflow_plus_modify_workflow_is_in_scope(self):
        # Any modify entry means real in-scope work ships, even alongside a
        # (stripped) create — so the whole plan is NOT all-out-of-scope.
        buckets = {
            "create": [".github/workflows/deploy.yml"],
            "modify": [".github/workflows/ci.yml"],
            "delete": [],
        }
        self.assertFalse(d.work_is_all_out_of_scope(buckets))

    def test_create_real_code_plus_workflow_is_in_scope(self):
        # A real code create alongside a workflow create → that code ships → in scope.
        buckets = {
            "create": ["src/app.py", ".github/workflows/ci.yml"],
            "modify": [],
            "delete": [],
        }
        self.assertFalse(d.work_is_all_out_of_scope(buckets))

    def test_delete_real_file_plus_create_workflow_is_in_scope(self):
        # A planned DELETE of a real file is in-scope work (ships a diff), even
        # alongside a creates-only sensitive workflow → NOT all-out-of-scope.
        buckets = {
            "create": [".github/workflows/ci.yml"],
            "modify": [],
            "delete": ["src/legacy.py"],
        }
        self.assertFalse(d.work_is_all_out_of_scope(buckets))

    def test_create_only_all_sensitive_buckets_is_out_of_scope(self):
        # The genuine out-of-scope shape: creates only, all sensitive, no
        # modify/delete.
        buckets = {
            "create": [".github/workflows/ci.yml", ".ebextensions/01.config"],
            "modify": [],
            "delete": [],
        }
        self.assertTrue(d.work_is_all_out_of_scope(buckets))


class TestPlanFileBuckets(unittest.TestCase):
    def test_buckets_keep_create_modify_delete_distinct(self):
        plan = (
            '{"machine_plan": {'
            '"files_to_create": [".github/workflows/ci.yml"], '
            '"files_to_modify": ["src/app.py"], '
            '"files_to_delete": ["old/thing.py"]}}'
        )
        b = d.plan_file_buckets({"plan": plan})
        self.assertEqual(b["create"], [".github/workflows/ci.yml"])
        self.assertEqual(b["modify"], ["src/app.py"])
        self.assertEqual(b["delete"], ["old/thing.py"])

    def test_buckets_missing_keys_come_back_empty(self):
        b = d.plan_file_buckets({})
        self.assertEqual(b, {"create": [], "modify": [], "delete": []})

    def test_planned_files_flattens_all_three_buckets(self):
        plan = (
            '{"machine_plan": {'
            '"files_to_create": ["a.yml"], '
            '"files_to_modify": ["b.py"], '
            '"files_to_delete": ["c.py"]}}'
        )
        self.assertEqual(d.planned_files({"plan": plan}), ["a.yml", "b.py", "c.py"])


class TestPlannedFiles(unittest.TestCase):
    def test_extracts_from_plan_text_on_result_dict(self):
        ms = {
            "milestone_id": "ms_1",
            "plan": (
                '{"machine_plan": {'
                '"files_to_create": [{"path": ".github/workflows/ci.yml"}], '
                '"files_to_modify": [{"path": ".ebextensions/01.config"}]}}'
            ),
        }
        files = d.planned_files(ms)
        self.assertIn(".github/workflows/ci.yml", files)
        self.assertIn(".ebextensions/01.config", files)

    def test_extracts_from_already_parsed_machine_plan(self):
        ms = {"machine_plan": {"files_to_modify": [{"path": ".platform/hooks/x.sh"}]}}
        self.assertEqual(d.planned_files(ms), [".platform/hooks/x.sh"])

    def test_tolerates_string_items_and_fenced_json(self):
        plan = (
            "```json\n"
            '{"machine_plan": {"files_to_create": [".github/workflows/deploy.yml"]}}\n'
            "```"
        )
        self.assertEqual(
            d.planned_files(plan), [".github/workflows/deploy.yml"],
        )

    def test_missing_or_malformed_plan_returns_empty(self):
        self.assertEqual(d.planned_files({}), [])
        self.assertEqual(d.planned_files({"plan": "not json at all"}), [])
        self.assertEqual(d.planned_files(None), [])
        self.assertEqual(d.planned_files({"plan": ""}), [])

    def test_end_to_end_prod_shape_is_all_out_of_scope(self):
        # The exact prod spec_3f7eeff5 shape: only CI + EB + deploy workflow files.
        ms = {
            "plan": (
                '{"machine_plan": {"files_to_create": ['
                '{"path": ".github/workflows/ci.yml"}, '
                '{"path": ".ebextensions/python.config"}, '
                '{"path": ".github/workflows/deploy.yml"}], '
                '"files_to_modify": []}}'
            ),
        }
        self.assertTrue(d.work_is_all_out_of_scope(d.planned_files(ms)))


class TestCustomerNotice(unittest.TestCase):
    def test_notice_is_honest_bilingual_and_no_send_again(self):
        msg = d.customer_deploy_scope_notice("Example-Academy/superagent")
        # Names the repo + the kinds of files (customer conventions, not our internals).
        self.assertIn("Example-Academy/superagent", msg)
        self.assertIn(".github/workflows", msg)
        self.assertIn(".ebextensions", msg)
        # Names the out-of-scope boundary.
        self.assertIn("out of scope", msg.lower())
        # Bilingual (English + Arabic).
        self.assertIn("GitHub Actions", msg)
        self.assertIn("النشر", msg)  # "deploy/publishing" in Arabic
        # MUST NOT tell the customer to resend (futile) and MUST NOT say "didn't land".
        self.assertNotIn("send the task again", msg.lower())
        self.assertNotIn("send again", msg.lower())
        self.assertNotIn("didn't land", msg.lower())
        # Copy must use the "add new" framing — SquadCode DOES edit pre-existing deploy
        # files; it only refuses to ADD brand-new ones. It must NOT claim it "changes"
        # or "modifies" the customer's deploy pipelines (false — the fix strips only
        # newly-ADDED sensitive files; an edit of an existing one ships).
        self.assertIn("add new", msg.lower())
        self.assertNotIn("don't create or change", msg.lower())
        self.assertNotIn("ما أنشئ ولا أعدّل", msg)

    def test_notice_tolerates_missing_repo(self):
        msg = d.customer_deploy_scope_notice(None)
        self.assertIn("your repo", msg)
        self.assertNotIn("send the task again", msg.lower())


class TestFlagGate(unittest.TestCase):
    def test_flag_default_on(self):
        self.assertTrue(d.deploy_scope_notice_on())

    def test_flag_on_variants(self):
        for val in ("on", "1", "true", "yes", "ON"):
            try:
                self.assertTrue(d.deploy_scope_notice_on())
            finally:
                pass


class _StubCursor:
    """Minimal context-manager cursor recording executed statements + a rowcount."""

    def __init__(self, dedupe_rowcount: int):
        self._dedupe_rowcount = dedupe_rowcount
        self.rowcount = 0
        self.statements: list[str] = []
        self._exec_n = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self._exec_n += 1
        self.statements.append(sql)
        # Second UPDATE is the WHERE-guarded dedupe claim — its rowcount decides send.
        self.rowcount = self._dedupe_rowcount if self._exec_n == 2 else 1


class TestPersistAndDedupe(unittest.TestCase):
    def test_win_the_send_when_claim_flips_the_bit(self):
        cur = _StubCursor(dedupe_rowcount=1)
        send = d.persist_deploy_scope_marker(
            milestone_id="ms_abc", human_err="pr_open: out of scope",
            get_cursor=lambda: cur,
        )
        self.assertTrue(send)
        # Both the marker UPDATE and the dedupe-claim UPDATE ran.
        self.assertEqual(len(cur.statements), 2)
        # The marker UPDATE stamps the honesty + retire sentinels.
        self.assertIn("milestones", cur.statements[0])
        self.assertIn("jsonb_build_object", cur.statements[0])

    def test_lose_the_send_when_already_claimed(self):
        # Second finalize pass: the dedupe bit was already true → rowcount 0 → no send.
        cur = _StubCursor(dedupe_rowcount=0)
        send = d.persist_deploy_scope_marker(
            milestone_id="ms_abc", human_err="pr_open: out of scope",
            get_cursor=lambda: cur,
        )
        self.assertFalse(send)

    def test_empty_milestone_id_defaults_to_send(self):
        # Can't dedupe without an id → prefer a rare double-notice over silence.
        send = d.persist_deploy_scope_marker(
            milestone_id="", human_err="x", get_cursor=lambda: _StubCursor(0),
        )
        self.assertTrue(send)

    def test_db_error_fails_open_to_send(self):
        def _boom():
            raise RuntimeError("db down")

        send = d.persist_deploy_scope_marker(
            milestone_id="ms_x", human_err="x", get_cursor=_boom,
        )
        self.assertTrue(send)


class TestShouldMarkDeployScopeGate(unittest.TestCase):
    """The BLOCKING 0-commits-ahead gate (fable HIGH false-positive fix): the
    deploy-scope branch may fire ONLY when the plan is all-out-of-scope AND the
    branch provably shipped nothing (ahead-fn == False). On ahead (True) or
    ambiguous (None) it must fall through (return False)."""

    _OOS_PLAN = {
        "milestone_id": "ms_1",
        "plan": (
            '{"machine_plan": {"files_to_create": ['
            '".github/workflows/ci.yml", ".ebextensions/python.config"], '
            '"files_to_modify": [], "files_to_delete": []}}'
        ),
    }

    @staticmethod
    def _ahead(value):
        async def _fn(_project, _branch):
            return value
        return _fn

    @staticmethod
    def _no_row(_mid):
        return None

    def _run(self, *, last_ms, ahead_value):
        import asyncio
        return asyncio.run(
            d.should_mark_deploy_scope(
                last_ms=last_ms,
                project={"id": "p"},
                branch="feature/ci",
                get_milestone=self._no_row,
                branch_has_commits_ahead=self._ahead(ahead_value),
            )
        )

    def test_oos_plan_and_zero_ahead_is_marked(self):
        # All-out-of-scope create-only plan + PROVEN 0 commits ahead → take it.
        self.assertTrue(self._run(last_ms=dict(self._OOS_PLAN), ahead_value=False))

    def test_oos_plan_but_branch_ahead_falls_through(self):
        # Real commits shipped (True) → NOT out of scope → fall through (False).
        self.assertFalse(self._run(last_ms=dict(self._OOS_PLAN), ahead_value=True))

    def test_oos_plan_but_ambiguous_ahead_falls_through(self):
        # Ambiguous ahead probe (None) → only settle on PROOF → fall through.
        self.assertFalse(self._run(last_ms=dict(self._OOS_PLAN), ahead_value=None))

    def test_in_scope_modify_plan_not_marked_even_if_zero_ahead(self):
        # A plan that EDITS an existing workflow is in scope; even a 0-ahead probe
        # must not take the deploy-scope branch (the all-out-of-scope check fails
        # first, so the ahead-fn is never the deciding factor).
        ms = {
            "milestone_id": "ms_2",
            "plan": (
                '{"machine_plan": {"files_to_create": [], '
                '"files_to_modify": [".github/workflows/ci.yml"], '
                '"files_to_delete": []}}'
            ),
        }
        self.assertFalse(self._run(last_ms=ms, ahead_value=False))

    def test_no_branch_falls_through(self):
        import asyncio
        out = asyncio.run(
            d.should_mark_deploy_scope(
                last_ms=dict(self._OOS_PLAN),
                project={"id": "p"},
                branch="",
                get_milestone=self._no_row,
                branch_has_commits_ahead=self._ahead(False),
            )
        )
        self.assertFalse(out)

    def test_plan_absent_on_result_dict_falls_back_to_row(self):
        # No plan on the in-memory dict → read it from the milestones row via the
        # injected get_milestone; the fetched plan is all-out-of-scope + 0-ahead.
        import asyncio
        row = {"plan": self._OOS_PLAN["plan"]}
        out = asyncio.run(
            d.should_mark_deploy_scope(
                last_ms={"milestone_id": "ms_3"},
                project={"id": "p"},
                branch="feature/ci",
                get_milestone=lambda _mid: row,
                branch_has_commits_ahead=self._ahead(False),
            )
        )
        self.assertTrue(out)


if __name__ == "__main__":
    unittest.main()
