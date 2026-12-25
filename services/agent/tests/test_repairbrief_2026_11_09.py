"""repairbrief 2026-11-09 (owner 20:24; forensic S-CPHC1Y step 5 / RC2):
the Jev false-completion repair pass gets the checker's reason, and a repair that
writes nothing says why.

Synthetic records of the S-CPHC1Y step-5 shape: the first pass changed 2 Student Portal
files (diff 207 chars, 3 rounds); Jev false_completion fc_p 0.90 >= conf_min 0.85; the
step carries one design criterion (bound by todo title) + 6 plan criteria + 2 planned files;
the ONE repair pass ran 19 rounds on the cross-model rung, wrote 0 files (GATE 3 "execution
produced 0 file changes"), and the first version was kept.
"""
import pytest

from v2 import tool_refusal as tr
from v2.orchestration import card_truth as ct
from v2.orchestration import repair_brief as rb
from v2.orchestration import repair_fallback as rf
from v2.orchestration import success_gate as sg

OLD_SUFFIX = (
    "\n\nA prior attempt reported success but the requested change "
    "was NOT actually delivered. Re-read the relevant source, then "
    "implement the ORIGINAL request end-to-end and verify the gap "
    "is closed."
)
TASK = "TODO 5/5 — send the course type from the certificates list (Student Portal)."
TITLE = "إرسال نوع الدورة من قائمة الشهادات في Student Portal"
DESIGN = "المتعلم يستطيع تحميل شهادة الدورة القصيرة من صفحة الشهادات في بوابة الطالب."
PLAN_CRIT = [
    "POST /v1/exportpdfb2b is called with the exact path (no trailing space) via a shared constant",
    "The B2B export payload contains courseId, Id, userId, certificateName and courseType ('short' or 'regular')",
    "The 'تنزيل الشهادة' button renders for short and regular courses (no template change)",
    "Id is taken as item.Id ?? item.id, not a bitwise OR",
    "Non-B2B (JSON) export path payload is unchanged",
    "Contract `export_pdf_b2b`: consumer calls POST /v1/exportpdfb2b.",
]
F1, F2 = "src/app/core/services/account.service.ts", "src/app/views/dashboard/certs/certs.component.ts"
PLAN = {"machine_plan": {
    "files_to_modify": [
        {"path": F1, "change_intent": "Fix exact path '/v1/exportpdfb2b' and expose it as a shared constant"},
        {"path": F2, "change_intent": "Send courseType in B2B export payload and fix Id fallback"}],
    "files_to_create": [], "acceptance_criteria": PLAN_CRIT}}
SPEC = {"id": "spec_x", "analysis": {"acceptance_coverage": [
    {"criterion": DESIGN, "covered_by_todo_titles": [TITLE]},
    {"criterion": "Another step's criterion", "covered_by_todo_titles": ["other step"]}]}}
TODO_ROW = {"id": "todo_5", "data": {"title": TITLE, "acceptance_check": ""}}
VERDICT = {"false_completion": True, "real_work": None, "scope_drift": None,
           "_p": {"false_completion": 0.9, "real_work": 0.37, "scope_drift": 0.2},
           "_saw": {"files": 2, "rounds": 3, "diff_chars": 207, "files_head": [F1, F2]}}
DIFF = ("--- a/" + F1 + "\n+++ b/" + F1 + "\n-  url = '/v1/exportpdfb2b ';\n+  url = '/v1/exportpdfb2b';\n"
        "--- a/" + F2 + "\n+++ b/" + F2 + "\n+    const id = item.Id || item.id;\n")
FIRST = {"ok": True, "commit_sha": "", "branch": "squadcode/portal", "files_changed": [F1, F2],
         "diff": DIFF, "diff_stat": "2 files changed, 3 insertions(+), 2 deletions(-)" + " " * 160,
         "tokens": {"rounds": 3}, "response": "Done."}
SESSION = {"id": "sess", "data": {"spec_id": "spec_x"}}
REPAIR_ZERO = {"ok": False, "response": "❌ Execution blocked: execution produced 0 file changes",
               "pr_url": None, "branch": "squadcode/portal", "files_changed": [],
               "exec_facts": {"rounds": 19, "max_rounds": 40, "write_file_calls": 0, "tool_errors": 0,
                              "write_errors": 0, "refusals": 0, "refusal_stop": False}}


def _brief(result=FIRST, **kw):
    writes = []
    out = rb.task(TASK, verdict=VERDICT, result=result, session=SESSION, todo_id="todo_5", plan_obj=PLAN,
                  expected_files=[F1, F2], loader=lambda s, t: (SPEC, TODO_ROW),
                  update_spec=lambda sid, **k: writes.append((sid, k)), **kw)
    return out, writes


def test_brief_carries_the_checker_verdict_and_what_it_saw():
    out, _ = _brief()
    assert out.startswith(TASK) and OLD_SUFFIX not in out
    assert "with confidence 0.90 (threshold 0.85)" in out
    assert "NOT delivered" in out
    assert "2 file(s) changed (" + F1 in out and "3 rounds" in out
    assert "Step goal: " + TITLE in out


def test_brief_lists_every_original_criterion_with_its_status():
    out, writes = _brief()
    assert DESIGN in out and "Another step's criterion" not in out
    for c in PLAN_CRIT:
        assert c in out
    # the previous diff never added courseType / certificateName / userId → NOT FOUND or PARTLY with names
    line = next(ln for ln in out.splitlines() if "courseType ('short'" in ln)
    assert ("NOT FOUND" in line or "PARTLY" in line) and "`courseType`" in line
    assert "`courseType`" in out.split("did not add:")[1]
    # Arabic design criterion names no identifier → UNPROVEN
    assert "UNPROVEN" in next(ln for ln in out.splitlines() if DESIGN in ln)
    # persisted statuses only (no code / diff text)
    (sid, kw), = writes
    rec = kw["analysis"]["repair_brief:todo_5"]
    assert sid == "spec_x" and len(rec["criteria"]) == 7 and "diff" not in str(rec)


def test_brief_names_planned_files_and_the_change_or_explain_instruction():
    out, _ = _brief()
    assert F1 + " [changed by the previous attempt] — Fix exact path" in out
    assert "Send courseType in B2B export payload" in out
    assert "EVERY numbered item" in out and "NO_CHANGES_NEEDED: <item number" in out
    assert "already in this workspace" in out


def test_brief_without_diff_marks_criteria_unproven_and_flags_untouched_files():
    first = dict(FIRST, diff="", files_changed=[F1])
    out, _ = _brief(result=first, persistent=False)
    assert "NOT FOUND" not in out and out.count("UNPROVEN") == 7
    assert F2 + " [NOT changed yet]" in out
    assert "may not be here" in out


def test_brief_without_criteria_falls_back_to_the_request():
    out = rb.task(TASK, verdict=VERDICT, result=FIRST, session=SESSION, todo_id="t", plan_obj={},
                  loader=lambda s, t: ({}, {}), update_spec=lambda *a, **k: None)
    assert "the ORIGINAL request above is the criterion" in out


def test_brief_never_raises_and_falls_back_to_legacy():
    def boom(*a):
        raise RuntimeError("db down")
    assert rb.task(TASK, verdict=VERDICT, result=FIRST, session=SESSION, todo_id="t", plan_obj=PLAN,
                   loader=boom) == TASK + OLD_SUFFIX
    assert "REPAIR BRIEF" in rb.task(TASK, verdict=VERDICT, result=FIRST, session={}, plan_obj=PLAN)  # no spec → plan
    assert rb.task(TASK, verdict=None, result=None, session=None, plan_obj=object(),
                   loader=lambda s, t: (None, None), update_spec=lambda *a, **k: None).startswith(TASK)


def test_spec_pipeline_wires_the_brief_into_the_jev_repair_pass():
    import inspect

    from v2.orchestration import spec_pipeline as sp
    src = inspect.getsource(sp._run_one_serial_todo_inner)
    blk = src.split('_jev_exec_verdict.get("false_completion") is True')[1].split("continue")[0]
    assert "_repair_brief.task(" in blk and "verdict=_jev_exec_verdict" in blk and "plan_obj=_plan_obj" in blk
    assert "was NOT actually delivered. Re-read" not in src     # the only copy lives in repair_brief


# ── 2. why the repair wrote nothing ───────────────────────────────────────

@pytest.mark.parametrize("cur,kind", [
    (REPAIR_ZERO, "stopped"),
    (dict(REPAIR_ZERO, exec_facts=dict(REPAIR_ZERO["exec_facts"], rounds=40)), "out_of_rounds"),
    (dict(REPAIR_ZERO, exec_facts=dict(REPAIR_ZERO["exec_facts"], write_errors=2, tool_errors=3)), "tool_errors"),
    (dict(REPAIR_ZERO, exec_facts=dict(REPAIR_ZERO["exec_facts"], refusal_stop=True)), "tool_errors"),
    ({"ok": True, "no_diff": True, "no_diff_reason": "account.service.ts:312 already sends courseType",
      "files_changed": [], "tokens": {"rounds": 7}}, "nothing_needed"),
    ({"ok": False, "response": "❌ Execution blocked: no_changes_needed_unsubstantiated\nNO_CHANGES_NEEDED: done",
      "files_changed": []}, "nothing_needed"),
    ({"ok": False, "response": "❌ Error: ReadTimeout", "files_changed": []}, "run_error"),
    ({"ok": False, "error": "execution only created documentation files", "files_changed": ["a.md"]},
     "changes_rejected"),
])
def test_zero_write_reason_is_classified(cur, kind):
    assert rb.classify_zero_write(cur)["kind"] == kind


def test_tool_errors_are_counted_on_the_run_and_reach_exec_facts():
    bctx = {}
    tr.after_tool("write_file", {"path": "x.ts"}, "❌ x.ts edit reverted — lint/syntax error", "/tmp", bctx)
    tr.after_tool("bash", {"command": "ls"}, "[error] Command timed out after 60s", "/tmp", bctx)
    tr.after_tool("read_file", {"path": "y.ts"}, "export const y = 1;", "/tmp", bctx)
    f = rb.exec_facts(19, 40, {"write_file_calls": 1}, bctx)
    assert f == {"rounds": 19, "max_rounds": 40, "write_file_calls": 1, "tool_errors": 2, "write_errors": 1,
                 "refusals": 0, "refusal_stop": False}


def test_claude_runner_gate3_zero_change_result_carries_the_facts():
    import inspect

    import claude_runner as cr
    src = inspect.getsource(cr)
    line = next(ln for ln in src.splitlines() if "Execution blocked: {_gate3_reason}" in ln and "return" in ln)
    assert '"exec_facts":' in line and "exec_facts(rounds, _max_tool_rounds, _tel, _bctx)" in line


def test_kept_prior_records_why_and_the_blocker_carries_it(monkeypatch):
    kept = rf.keep_prior_ok(FIRST, REPAIR_ZERO, None)
    assert kept[rf.KEPT_PRIOR_KEY] and kept["files_changed"] == [F1, F2]
    assert kept[rb.ZERO_WRITE_KEY]["kind"] == "stopped" and kept[rb.ZERO_WRITE_KEY]["rounds"] == 19
    seen = []
    orig = sg.record_blocker
    monkeypatch.setattr(sg, "record_blocker",
                        lambda *a, **k: orig(*a, update_spec=lambda sid, **kk: seen.append(kk), **k))
    assert sg.record_exec_blockers("spec_x", "todo_5", kept, VERDICT) == sg.REPAIR_FAILED
    rec = seen[0]["analysis"]["sg_blocker:repair_failed:todo_5"]
    assert rec["kind"] == "repair_failed" and rec["repair"]["kind"] == "stopped"
    assert rec["detail"] == "repair pass failed; the prior attempt was kept"


def test_nothing_needed_repair_keeps_the_delivered_first_version():
    nc = {"ok": True, "no_diff": True, "no_diff_reason": "already there", "files_changed": [], "commit_sha": "",
          "branch": "", "tokens": {"rounds": 6}}
    kept = rf.keep_prior_ok(FIRST, nc, None)
    assert kept[rf.KEPT_PRIOR_KEY] and kept["files_changed"] == [F1, F2] and kept["branch"] == "squadcode/portal"
    assert kept[rb.ZERO_WRITE_KEY]["kind"] == "nothing_needed"
    # a first pass that changed nothing is not "delivered" → the repair's result wins (legacy)
    assert rf.keep_prior_ok(dict(FIRST, files_changed=[], commit_sha=""), nc, None) is nc


# ── 3. the honest repair line ─────────────────────────────────────────────

def _blk(kind=None):
    b = {"kind": sg.REPAIR_FAILED, "ref": "todo_5", "step_no": 5, "project_name": "Student Portal",
         "pr_url": "https://github.com/acme/portal/pull/245"}
    if kind:
        b["repair"] = {"kind": kind, "detail": "x"}
    return b


@pytest.mark.parametrize("kind", rb.KINDS)
def test_repair_line_says_why_the_repair_changed_nothing(kind):
    en = ct.blocker_line(_blk(kind), ar=False)
    assert en.startswith("Step 5 (Student Portal): Squad's check judged the first version of this step incomplete, and "
                         + rb.WHY_EN[kind] + ", so the first version was kept — that first version is what is in "
                         "pull request #245.")
    assert rb.WHY_AR[kind] in ct.repair_sentence_ar(_blk(kind))


def test_arabic_reader_gets_the_reason_through_the_language_layer(monkeypatch):
    line = ct.blocker_line(_blk("stopped"), ar=True)
    assert rb.WHY_EN["stopped"] in line or rb.WHY_AR["stopped"] in line
