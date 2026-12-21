"""Final-message clarity + docs todos.

Incident 2026-10-21 ~10:55 UTC, Slack, super-admin, Example-Academy/superagent
PR #19 (session 6a34b579): step 5/5 "update deployment guide for ECR and HTTPS
redirect" was a DOCS-only todo; GATE 3 blocked it 3× ("execution only created
documentation files") → milestone error "exhausted retries" → cause unknown →
the customer got "didn't land — please send it again" in the step message AND
"didn't land on our end — please send the task again, and if it keeps failing
rephrase it…" in the final summary, under a header that mixed PRs and steps
("1 pull request ready, 1 couldn't be completed").
"""
from __future__ import annotations

import re
from unittest import mock

import pytest

from v2 import channel_markup as cm
from v2 import docs_todo as dt
from v2.gates import validate_execution_result
from v2.orchestration import failure_copy as fc
from v2.orchestration import spec_pipeline as sp
from v2.orchestration import spec_pipeline_v2 as v2p

PR = "https://github.com/Example-Academy/superagent/pull/19"
WHAT_FIXED = (
    "The deploy pipeline now builds the Super Agent container image on each deploy. "
    "It logs in to Amazon ECR, tags the image with the release version and as latest, "
    "and pushes both tags to the **Super Agent** ECR repository."
)
TODO5 = {
    "title": "Super Agent: update deployment guide for ECR and HTTPS redirect",
    "description": ("Update the existing deployment guide, which still describes the "
                    "S3-bundle flow and port 80 being closed."),
    "todo_type": "code_change",
    "touches_files_glob": ["**/*.md"],
}
RESEND = re.compile(r"send (it|the task|the request) again|re-?send|rephras|didn't land", re.I)


def _incident_rows(err5: str = "exhausted retries") -> list[dict]:
    rows = [dict(ok=True, milestone_id=f"ms{i}", project_name="Super Agent", project_id="p",
                 pr_url=PR, files_changed=[".github/workflows/deploy.yml"], step_no=i, steps_total=5,
                 attempt_no=1)
            for i in range(1, 5)]
    rows.append(dict(ok=False, milestone_id="ms5", project_name="Super Agent", project_id="p",
                     pr_url="", error=err5, step_no=5, steps_total=5, attempt_no=3))
    return rows


@pytest.fixture(autouse=True)
def _flags(monkeypatch):
    # The guards appended after the failure block read DB-backed flags; keep the
    # summary deterministic and offline.
    monkeypatch.setattr(sp, "_milestone_customer_summary", lambda _mid: WHAT_FIXED)


def _summary(rows, **kw) -> str:
    return sp._format_final_summary(rows, **kw)


# ── the exact incident, rendered for Slack ──────────────────────────────────

EXPECTED_SLACK_SUMMARY = (
    "*⚠️ Partly done — 4 of 5 steps done, in 1 pull request; step 5 not done.*\n"
    "\n"
    "*Super Agent*\n"
    "_Steps 1–4 are in this pull request._\n"
    "\n"
    "*What the plan was:*\n"   # the plan-time summary, labelled honestly
    "The deploy pipeline now builds the Super Agent container image on each deploy. "
    "It logs in to Amazon ECR, tags the image with the release version and as latest, "
    "and pushes both tags to the *Super Agent* ECR repository.\n"
    "\n"
    f"🔗 Review & merge: {PR}\n"
    "📝 1 file changed — .github/workflows/deploy.yml\n"
    "\n"
    "❌ *Step 5 (Super Agent)* — it couldn't be completed automatically. "   # cardfix: step + project named,
    f"Steps 1–4 of Super Agent are in pull request #{PR.rsplit('/', 1)[-1]}.\n"   # + what of it shipped
    "Nothing was changed for this step, and it's logged for our team.\n"
    "\n"
    "---\n"
    "_Send your next task whenever you're ready._"
)

EXPECTED_SLACK_STEP5 = (
    "\n❌ *Step 5 of 5 — not done*\n"
    "_Super Agent: update deployment guide for ECR and HTTPS redirect_\n"
    "\n"
    "The docs step couldn't be completed automatically.\n"
    "Nothing was changed for this step, and it's logged for our team."
)


def test_incident_step_message_renders_clean_slack_mrkdwn():
    tr = {"ok": False, "milestones": [dict(ok=False, project_name="Super Agent", error="")]}
    out = cm.to_channel(v2p._format_todo_preview_message(TODO5, tr, 4, 5), "slack")
    assert out == EXPECTED_SLACK_STEP5
    assert "did not fully succeed" not in out and not RESEND.search(out)


def test_failed_step_listed_once_and_counted_in_steps():
    out = _summary(_incident_rows())
    assert out.count("❌") == 1
    assert len(re.findall(r"(?i)step 5", out)) == 2   # header count + the one reason line
    assert "pull request ready" not in out and "couldn't be completed." not in out.split("\n")[0]
    assert "Built on attempt" not in out and "Failed after" not in out


def test_summary_keeps_attention_status_prefix():
    from v2 import request_status as rs
    st, _sup, _f = rs.classify(_summary(_incident_rows()))
    assert st == rs.ATTENTION


def test_docs_gate_error_classified_and_honest():
    err = "Gate blocked: execution only created documentation files (1 .md files, 0 code files)"
    assert v2p._classify_failure_cause(err) == "executor_docs_only"
    out = _summary(_incident_rows(err))
    assert "❌ *Step 5 (Super Agent)* — the change came back as documentation only" in out
    reason, nxt = fc.customer_failure(err, docs=True)
    assert reason.startswith("the docs step couldn't be completed automatically: ")
    assert "safety check" in reason and nxt


def test_exhaustion_stash_preserves_docs_gate_error():
    from v2.agents import exhaustion_error as ee
    assert "executor_docs_only" not in ee._SKIP_CAUSES


def test_ledger_owner_for_new_cause():
    from observability.failure_ledger import CAUSE_OWNER
    assert CAUSE_OWNER["executor_docs_only"] == ("executor", "squad")


@pytest.mark.parametrize("cause", sorted(fc.CLEAR_REASON))
def test_no_resend_or_rephrase_advice_for_any_cause(cause):
    texts = [fc.CLEAR_REASON[cause], fc.CLEAR_NEXT.get(cause, fc.NEXT_DEFAULT)]
    for t in texts:
        assert not RESEND.search(t), (cause, t)


@pytest.mark.parametrize("err", [
    "", "exhausted retries", "some totally novel error xyz", "no heartbeat in 600s",
    "Analysis produced no output", "execution produced 0 file changes",
    "customer_summary_engineering_changelog: forbidden engineering tokens",
])
def test_scrub_never_advises_resend(err):
    assert not RESEND.search(v2p.scrub_error_for_customer(err))


def test_steps_phrase():
    assert fc.steps_phrase([5]) == "step 5"
    assert fc.steps_phrase([3, 5]) == "steps 3 and 5"
    assert fc.steps_phrase([1, 2, 3, 4]) == "steps 1–4"
    assert fc.steps_phrase([1, 2, 4]) == "steps 1, 2 and 4"


def test_no_pr_failure_header_counts_steps():
    rows = [dict(ok=False, milestone_id="m1", project_name="A", project_id="a", error="x", step_no=1, steps_total=2),
            dict(ok=True, milestone_id="m2", project_name="A", project_id="a", no_diff=True, step_no=2, steps_total=2)]
    out = sp._format_final_summary(rows)
    assert out.startswith("*❌ Couldn't finish — 1 of 2 steps done, no pull request was opened; step 1 not done.*")


def test_rows_without_step_numbers_fall_back_to_legacy_header():
    rows = [{k: v for k, v in r.items() if k != "step_no"} for r in _incident_rows()]
    assert sp._format_final_summary(rows).startswith("*⚠️ Partly done — 1 pull request ready")


def test_multi_project_failed_step_listed_once():
    rows = _incident_rows()
    rows.append(dict(ok=False, milestone_id="ms6", project_name="Portal", project_id="q",
                     pr_url="", error="exhausted retries", step_no=5, steps_total=5))
    out = _summary(rows)
    assert out.count("❌ *Step 5 (Portal, Super Agent)*") == 1


# ── channel markup ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("channel,expected", [
    ("slack", "*Title*\n*bold* _u_ ~s~ <https://x.io/a|link>\n• item\n`**code**`"),
    ("whatsapp", "*Title*\n*bold* _u_ ~s~ link (https://x.io/a)\n- item\n`**code**`"),
    ("telegram", "*Title*\n*bold* _u_ s [link](https://x.io/a)\n- item\n`**code**`"),
    ("web", "## Title\n**bold** __u__ ~~s~~ [link](https://x.io/a)\n- item\n`**code**`"),
])
def test_to_channel(channel, expected):
    src = "## Title\n**bold** __u__ ~~s~~ [link](https://x.io/a)\n- item\n`**code**`"
    assert cm.to_channel(src, channel) == expected


def test_to_channel_keeps_native_markup_and_fences():
    src = "*already* _it_ <https://a|b> snake_case_name\n```\n**x** [a](https://b)\n```"
    assert cm.to_channel(src, "slack") == src




# ── docs todos (GATE 3) ─────────────────────────────────────────────────────

def test_incident_todo_is_docs_kind():
    assert fc.todo_is_docs(TODO5)
    assert fc.todo_is_docs({"data": TODO5})
    assert dt.classify_todo_kind(title=TODO5["title"], touches_files_glob=["**/*"]) == "docs"


@pytest.mark.parametrize("kw", [
    dict(title="Fix the docs page rendering bug", description="the component crashes"),
    dict(title="Add login rate limit", touches_files_glob=["**/*"]),
    dict(title="Update guide", planned_files=["src/x.py"]),
])
def test_code_todos_are_not_docs(kw):
    assert dt.classify_todo_kind(**kw) == "code"


def test_gate3_accepts_docs_only_for_docs_todo():
    assert validate_execution_result(["docs/DEPLOYMENT.md"], "done", docs_intent=True) == (True, "ok_docs")


def test_gate3_still_blocks_docs_only_for_code_todo():
    ok, why = validate_execution_result(["README.md"], "done")
    assert not ok and "only created documentation files" in why


def test_stamp_steps_and_step_fields():
    completed = [{"todo_id": "t1", "milestones": [{"project_id": "p"}]},
                 {"todo_id": "t2", "milestones": [{"project_id": "p"}]}]
    fc.stamp_steps(completed, ["t1", "t2"])
    assert completed[1]["milestones"][0] == {"project_id": "p", "todo_id": "t2", "step_no": 2, "steps_total": 2}
    assert fc.step_fields("tX", ["t1"]) == {}


def test_cascade_message_has_no_resend_advice():
    msg = fc.cascade_message("app_token", 3, 2)
    assert msg.startswith("🛑 Stopped after 3 steps in a row failed") and not RESEND.search(msg)


def test_gate3_docs_intent_hook():
    assert dt.gate3_docs_intent(["src/a.py"], "x", {}, None, None) is False
    with mock.patch.object(dt, "_todo_row", return_value=dict(TODO5)):
        assert dt.gate3_docs_intent(["docs/DEPLOY.md"], "x", {"todo_id": "t5"}, None, None) is True


def test_docs_intent_for_run_uses_todo_and_plan():
    assert dt.docs_intent_for_run(todo=TODO5, plan_machine={"files_to_modify": ["DEPLOYMENT.md"]})
    assert not dt.docs_intent_for_run(todo=TODO5 | {"touches_files_glob": ["**/*"]},
                                      plan_machine={"files_to_modify": ["src/app.py"]})
    with mock.patch.object(dt, "_todo_row", return_value=dict(TODO5)):
        assert dt.docs_intent_for_run(todo_id="todo_74618e9c28b24a86")


@pytest.mark.parametrize("path,is_doc", [
    ("docs/DEPLOYMENT.md", True), ("README", True), ("guide.rst", True), ("docs/notes.txt", True),
    ("requirements.txt", False), ("CMakeLists.txt", False), (".github/workflows/deploy.yml", False),
])
def test_is_docs_path(path, is_doc):
    assert dt.is_docs_path(path) is is_doc
