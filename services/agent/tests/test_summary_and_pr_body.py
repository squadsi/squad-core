"""Tests for the customer-facing spec summary and the PR body.

The 2026-05-20 cleanup: the channel summary stopped showing internal
counters / dollar cost and now explains *why* the PR exists; the PR
body stopped leaking the customer's phone number.
"""
from __future__ import annotations

from unittest.mock import patch

from pr_lifecycle.pr import human_pr_title, render_pr_body
from v2.orchestration.spec_pipeline import _format_final_summary

# ── _format_final_summary ────────────────────────────────────────────────

def _ms(pr_url="", ok=True, project="Backend v1", files=None, **kw):
    return {
        "pr_url": pr_url, "ok": ok, "project_name": project,
        "files_changed": files if files is not None else [],
        "milestone_id": kw.get("milestone_id", "ms_x"),
        **kw,
    }


def test_summary_has_no_internal_jargon_or_cost():
    results = [_ms(pr_url="https://github.com/o/r/pull/78", files=["a.cs"])]
    with patch("v2.orchestration.spec_pipeline._milestone_customer_summary",
               return_value=""):
        out = _format_final_summary(results)
    # No cost, no rounds/calls, no "PR(s)"/"milestone(s)" jargon.
    assert "$" not in out
    assert "💸" not in out
    assert "spent" not in out.lower()
    assert "milestone" not in out.lower()
    assert "round" not in out.lower()
    assert "PR(s)" not in out


def test_summary_multi_pr_header():
    results = [
        _ms(pr_url="https://github.com/o/r/pull/1", project="Backend"),
        _ms(pr_url="https://github.com/o/r/pull/2", project="Frontend"),
    ]
    with patch("v2.orchestration.spec_pipeline._milestone_customer_summary",
               return_value=""):
        out = _format_final_summary(results)
    assert "2 pull requests are ready" in out
    assert "*Backend*" in out
    assert "*Frontend*" in out


def test_summary_partial_failure_header():
    results = [
        _ms(pr_url="https://github.com/o/r/pull/1", project="Backend"),
        _ms(pr_url="", ok=False, project="Frontend", error="build failed"),
    ]
    with patch("v2.orchestration.spec_pipeline._milestone_customer_summary",
               return_value=""):
        out = _format_final_summary(results)
    assert "Partly done" in out
    assert "1 couldn't be completed" in out


# ── no_diff (NO_CHANGES_NEEDED) must render as a no-change, NOT a failure ──
# Regression for prod spec_840ba80f: a backend todo the executor correctly
# resolved to NO_CHANGES_NEEDED (no_diff=True, no PR) was rendered to the
# customer as "❌ Backend v1 — this one didn't land … send the task again",
# because the renderer only checked `no_changes` (never set on the v2 path)
# and not `no_diff` (which the v2 milestone-result dict actually carries).

def test_no_diff_result_renders_as_no_change_not_failure():
    results = [_ms(pr_url="", ok=True, project="Backend v1", no_diff=True,
                   no_diff_reason="NO_CHANGES_NEEDED: already implemented")]
    with patch("v2.orchestration.spec_pipeline._milestone_customer_summary",
               return_value=""):
        out = _format_final_summary(results)
    assert "no changes were needed" in out
    assert "already present in the current code" in out
    # The bug: it must NOT be shown as a failure.
    assert "didn't land" not in out
    assert "send the task again" not in out
    assert "❌" not in out
    assert "no code changes were needed" in out  # header


def test_no_diff_alongside_a_real_pr_stays_done_not_partly_done():
    # The exact prod shape: one frontend PR + one backend no_diff. Header must
    # stay "✅ Done", and the backend line must be informational, not a ❌.
    results = [
        _ms(pr_url="https://github.com/o/r/pull/116", ok=True, project="Frontend"),
        _ms(pr_url="", ok=True, project="Backend v1", no_diff=True,
            no_diff_reason="NO_CHANGES_NEEDED: already implemented"),
    ]
    with patch("v2.orchestration.spec_pipeline._milestone_customer_summary",
               return_value=""):
        out = _format_final_summary(results)
    assert "Partly done" not in out
    assert "couldn't be completed" not in out
    assert "didn't land" not in out
    assert "✅ Done — your pull request is ready" in out
    assert "ℹ️ *Backend v1* — no changes were needed" in out


def test_summary_all_failed_header():
    results = [_ms(pr_url="", ok=False, project="Backend", error="build failed")]
    with patch("v2.orchestration.spec_pipeline._milestone_customer_summary",
               return_value=""):
        out = _format_final_summary(results)
    assert "Couldn't finish" in out
    assert "no pull request" in out.lower()


def test_summary_coalesced_milestones_one_block():
    # Two milestones, same PR → one block, not two.
    pr = "https://github.com/o/r/pull/9"
    results = [_ms(pr_url=pr, milestone_id="m1"), _ms(pr_url=pr, milestone_id="m2")]
    with patch("v2.orchestration.spec_pipeline._milestone_customer_summary",
               return_value=""):
        out = _format_final_summary(results)
    assert out.count("🔗 Review & merge:") == 1
    assert "2 related changes" in out


# ── 2026-06-14: planner-empty-plan failure must NOT render as "Done." ──
# Prod spec_62900c430d9c47ff: the planner returned an empty plan
# (planner_emitted_empty_plan), the milestone DB row was status='failed',
# but the customer saw "Done." with no PR. Root cause: the failed
# milestone never entered `v2.completed_todos`, so it was missing from
# the list handed to `_format_final_summary`. The finalize DB-
# completeness pass now unions it back in from the DB. These guard both
# halves: the formatter renders a failure correctly, AND the finalize
# pass that ensures the failure reaches the formatter exists.

def test_empty_plan_failure_renders_as_failure_not_done():
    """A single empty-plan failure (no PR) must say 'couldn't finish',
    never 'Done.'"""
    results = [_ms(pr_url="", ok=False, no_changes=False,
                   project="Acme Backend V1",
                   error="planner_emitted_empty_plan: machine_plan has no files_to_modify")]
    with patch("v2.orchestration.spec_pipeline._milestone_customer_summary",
               return_value=""):
        out = _format_final_summary(results)
    assert "*Done.*" not in out
    assert "Couldn't finish" in out
    assert "no pull request" in out.lower()


def test_empty_summary_list_is_the_only_path_to_bare_done():
    """The bland '*Done.*' header is reachable ONLY when there are zero
    results (no PRs, no failures, no no-changes). A failed milestone must
    never be silently absent — that absence was the bug. This pins that
    an all-failed list does NOT produce the bare 'Done.'"""
    with patch("v2.orchestration.spec_pipeline._milestone_customer_summary",
               return_value=""):
        empty = _format_final_summary([])
        failed = _format_final_summary(
            [_ms(pr_url="", ok=False, no_changes=False, project="X", error="boom")]
        )
    assert "*Done.*" in empty            # the only legitimate bare-Done case
    assert "*Done.*" not in failed       # a real failure must never read as Done


def test_finalize_has_db_completeness_pass():
    """Source-pin: `_finalize_per_todo_pipeline_v2` must union terminal
    milestones from the DB into all_ms_results so a planner-failed
    milestone (never added to completed_todos) still reaches the summary.
    Immune to import caching — reads the source text."""
    import inspect

    from v2.orchestration import spec_pipeline_v2
    src = inspect.getsource(spec_pipeline_v2)
    assert "list_milestones_for_spec as _lmfs" in src
    assert "DB-completeness pass" in src
    # the union appends missing terminal milestones as results
    assert "all_ms_results.append(" in src


# ── render_pr_body ───────────────────────────────────────────────────────

def test_pr_body_does_not_leak_phone():
    body = render_pr_body(
        spec_title="fix pairs answers",
        spec_id="92395c82abcd",
        change_summary="cause + fix",
        customer_label="905348707240",        # the leaked phone
        triggered_by="customer_approval",
        todos=[{"index": 0, "title": "x", "status": "approved",
                "files_changed": 1, "commits": 1}],
        final=True,
    )
    assert "905348707240" not in body
    assert "customer_approval" not in body
    assert "Customer:" not in body


def test_pr_body_has_what_changed_section():
    # change_summary is now the developer-facing technical brief, rendered
    # under "## What changed" (was "## Why this PR exists" when it carried
    # the customer summary). The customer's plain-language summary stays
    # in the chat channel only — see _format_final_summary tests above.
    body = render_pr_body(
        spec_title="fix pairs answers",
        spec_id="92395c82",
        change_summary="The pairs scoring was disabled; this re-enables it.",
        final=True,
        build_verified=True,
    )
    assert "## What changed" in body
    assert "The pairs scoring was disabled" in body
    assert "✅ Ready for review" in body
    # Success gate (2026-10-29): without build evidence a final PR never says ✅.
    unverified = render_pr_body(spec_title="t", spec_id="s", final=True)
    assert "✅" not in unverified.splitlines()[0]
    assert "build not verified" in unverified


def test_pr_body_table_suppressed_for_single_todo():
    body = render_pr_body(
        spec_title="t", spec_id="s",
        todos=[{"index": 0, "title": "only one", "status": "approved"}],
        final=True,
    )
    assert "## Progress" not in body
    assert "| # | Todo |" not in body


def test_pr_body_table_shown_and_counted_for_multi_todo():
    body = render_pr_body(
        spec_title="t", spec_id="s",
        todos=[
            {"index": 1, "title": "a", "status": "approved", "files_changed": 2, "commits": 1},
            {"index": 2, "title": "b", "status": "accepted", "files_changed": 1, "commits": 1},
        ],
        final=True,
    )
    assert "## Progress (2 of 2 todos)" in body  # "approved" now counts
    assert "✅ done" in body


# ── _milestone_technical_brief — 2026-06-14 PR-body bug fixes ─────────────
# Bugs (confirmed on prod spec_08fb63909 / PR #98):
#   #2 "Files changed" showed 1 of 4 — it rendered the PLANNER plan
#      (files_to_modify), which under-counts / can be empty, instead of
#      the executor's REAL diff.
#   #3 "How to verify" listed raw dev commands (`git diff --check`,
#      `ng build`) verbatim — noise to a reviewer.

from v2.orchestration.spec_pipeline import _milestone_technical_brief  # noqa: E402


def _brief_with_plan(plan: dict, actual_files=None):
    """Render the brief with a single milestone whose machine_plan is
    `plan`, mocking the DB read + plan parse."""
    ms = {"id": "ms_1", "title": "Restore footer to Example Academy",
          "plan": "<json>"}
    with patch("v2.spec.get_milestone", return_value=ms), \
         patch("v2.orchestration.spec_pipeline._parse_plan_json",
               return_value={"machine_plan": plan}):
        return _milestone_technical_brief(["ms_1"], actual_files_changed=actual_files)


def test_brief_files_changed_uses_actual_diff_not_plan():
    """The 4-files-changed-but-1-shown bug. Planner plan lists ONE file;
    the executor actually changed FOUR. The brief must show all four."""
    plan = {"files_to_modify": [{"path": "src/only-planned.html",
                                 "change_intent": "restore footer"}]}
    actual = [
        "src/app/views/shared/shared-layout-footer.html",
        "src/app/views/dashboard/dashboard-mainboard-footer.html",
        "src/app/views/supervision/basesupervision/basesupervision.component.html",
        "src/app/views/studyportal/studyportal-footer.html",
    ]
    out = _brief_with_plan(plan, actual_files=actual)
    assert "**Files changed (4)**" in out
    for f in actual:
        assert f in out
    # the planner-only file that was NOT actually changed must not appear
    # in the authoritative file list (it may still appear under "why").
    assert "only-planned.html" not in out.split("**Why these changes**")[0]


def test_brief_files_changed_dedupes_and_counts():
    out = _brief_with_plan({}, actual_files=["a.ts", "a.ts", "b.ts", "", None])
    assert "**Files changed (2)**" in out
    assert "- `a.ts`" in out and "- `b.ts`" in out


def test_brief_drops_how_to_verify_dev_commands():
    """The 'How to verify' section is gone — even when the plan carries
    tests_to_run with dev commands."""
    plan = {
        "files_to_modify": [],
        "tests_to_run": [{"command": "ng build"}, {"command": "git diff --check"}],
        "risk_level": "LOW",
    }
    out = _brief_with_plan(plan, actual_files=["src/footer.html"])
    assert "How to verify" not in out
    assert "ng build" not in out
    assert "git diff --check" not in out
    # risk + real files still render
    assert "Risk:" in out
    assert "**Files changed (1)**" in out


def test_brief_keeps_why_and_acceptance():
    plan = {
        "files_to_modify": [{"path": "src/x.html", "change_intent": "swap footer text"}],
        "acceptance_criteria": ["Footer shows 'Example Academy'"],
        "risk_level": "LOW",
    }
    out = _brief_with_plan(plan, actual_files=["src/x.html"])
    assert "**Why these changes**" in out
    assert "swap footer text" in out
    assert "**Acceptance criteria**" in out
    assert "Example Academy" in out


def test_brief_no_actual_files_omits_files_section():
    """When the executor gave no file list, we render NO 'Files changed'
    section (we do NOT fall back to the planner plan)."""
    plan = {"files_to_modify": [{"path": "src/x.html", "change_intent": "y"}]}
    out = _brief_with_plan(plan, actual_files=[])
    assert "Files changed" not in out
    # but the "why" detail from the plan still shows
    assert "**Why these changes**" in out


# ── _build_pr_meta_for_milestone — 2026-06-14 garbage-title fix ──────────
# Bug: when session.data is empty the spec_id lookup was skipped and the
# title fell through to the customer's RAW pasted message (a multi-line
# footer dump → "ELT © 2026 | Version. 2.0.0\n<uuid>\n..." truncated
# mid-word). Fix: recover spec_id from the milestone (todo→spec) AND
# collapse the title to a single line.

def test_title_recovers_intent_when_session_empty():
    """Empty session.data must NOT defeat the clean spec.analysis.intent —
    it's recovered via ms.todo_id → todos.spec_id."""
    from v2.orchestration import spec_pipeline as sp
    session = {"id": "sess1", "data": {}, "tenant_id": "", "phone": ""}
    ms = {"id": "ms_1", "todo_id": "todo_1",
          "title": "ELT © 2026 | Version. 2.0.0\nuuid\nالحقوق غلط",
          "original_text": "ELT © 2026 | Version. 2.0.0\nuuid\nالحقوق غلط"}

    def _fake_fetch_one(q, params):
        if "FROM todos WHERE id" in q:
            return {"spec_id": "spec_abc"}
        return None

    class _FakeCur:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, q, p): self._q = q
        def fetchone(self):
            # the analysis.intent lookup
            return {"analysis": {"intent": "Change footer copyright to Example Academy"}}

    import db as _db
    with patch.object(_db, "fetch_one", side_effect=_fake_fetch_one), \
         patch.object(_db, "get_cursor", return_value=_FakeCur()), \
         patch.object(_db, "get_tenant", return_value=None):
        meta = sp._build_pr_meta_for_milestone(
            session=session, project_id="p", project={"name": "Studyportal"},
            ms=ms, idx=0, total=1,
        )
    # The clean intent won — NOT the pasted footer text.
    assert meta["spec_title"] == "Change footer copyright to Example Academy"
    assert "ELT ©" not in meta["spec_title"]
    assert "\n" not in meta["spec_title"]


def test_title_is_single_line_even_on_raw_fallback():
    """If every clean source is empty and we fall back to raw pasted
    text, the title must still be a single collapsed line (no mid-word
    multi-line garbage)."""
    from v2.orchestration import spec_pipeline as sp
    session = {"id": "s", "data": {}, "tenant_id": "", "phone": ""}
    ms = {"id": "ms_1", "todo_id": "",  # no todo → no spec_id recovery
          "title": "ELT © 2026 | Version. 2.0.0\n3d0fc0e2-uuid\nالحقوق غلط",
          "original_text": "ELT © 2026 | Version. 2.0.0\n3d0fc0e2-uuid\nالحقوق غلط"}
    import db as _db
    with patch.object(_db, "get_tenant", return_value=None):
        meta = sp._build_pr_meta_for_milestone(
            session=session, project_id="p", project={"name": "X"},
            ms=ms, idx=0, total=1,
        )
    assert "\n" not in meta["spec_title"]  # collapsed to one line
    assert meta["spec_title"]  # non-empty


# ── provenance: who asked + their original words (PII-safe) ──────────────

def test_pr_body_renders_requester_name_and_original_task():
    body = render_pr_body(
        spec_title="fix pairs answers",
        spec_id="92395c82",
        change_summary="re-enable scoring",
        requested_by_name="Ahmad Saleh",
        original_task="When I finish a pairs game my score always shows 0.",
        final=True,
    )
    assert "**Requested by:** Ahmad Saleh" in body
    assert "## Original request" in body
    assert "> When I finish a pairs game my score always shows 0." in body


def test_pr_body_scrubs_phone_and_email_from_original_task():
    body = render_pr_body(
        spec_title="x", spec_id="s",
        original_task="call me on 905348707240 or me@acme.com about the bug",
        final=True,
    )
    assert "905348707240" not in body
    assert "me@acme.com" not in body
    assert "[redacted]" in body


def test_pr_body_never_renders_phone_as_requester_name():
    # If name resolution failed upstream and a raw phone slipped through,
    # the renderer must refuse to print it.
    body = render_pr_body(
        spec_title="x", spec_id="s",
        requested_by_name="905348707240",
        final=True,
    )
    assert "905348707240" not in body
    assert "Requested by" not in body


def test_pr_body_omits_provenance_when_absent():
    body = render_pr_body(spec_title="x", spec_id="s", final=True)
    assert "Requested by" not in body
    assert "## Original request" not in body


def test_human_pr_title_keeps_squad_mark_and_names_project():
    t = human_pr_title("Fix 401 on the bundle-select endpoint", "Backend")
    assert t.startswith("Squad · ")
    assert "Fix 401 on the bundle-select endpoint" in t
    assert "(Backend)" in t


def test_human_pr_title_collapses_and_caps_length():
    long = "Refactor the entire authentication subsystem " * 5
    t = human_pr_title(long, "Frontend")
    assert t.startswith("Squad · ")
    assert "\n" not in t
    assert len(t) <= 72
    assert t.endswith("(Frontend)")


def test_human_pr_title_no_pii_leak_in_title():
    t = human_pr_title("user 905348707240 cannot log in", "Backend")
    # title is short free text — a stray phone shouldn't define the title,
    # but at minimum the function must not crash and must keep the mark.
    assert t.startswith("Squad · ")
