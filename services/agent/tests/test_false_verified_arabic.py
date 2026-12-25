"""Regression: an Arabic run ended «verified» / «Requested items: 2/2 delivered» without the requested test.

judges' page acceptance, 25 Dec 2026, run 88721fc3f9df. Request: «أضف نقطة نهاية GET /books/count تعيد عدد الكتب،
وأضف اختبارًا لها». Plan step 2 «إضافة اختبار آلي…» (Done when: the suite passes «وفيها الاختبار الجديد») ended
«❌ not done»; the pull request changed only app.py and README.md; the verdict still said verified, 2/2 delivered.
"""
from __future__ import annotations

import os
import subprocess

import pytest

from agent.ci.preflight import PreflightResult
from v2 import requirements_coverage as rc
from v2 import step_evidence as se
from v2.orchestration import gate_checks as gc
from v2.orchestration import success_gate as sg

REQUEST = "أضف نقطة نهاية GET /books/count تعيد عدد الكتب، وأضف اختبارًا لها"

# The plan exactly as the run showed it (titles + «Done when»).
PLAN = [
    {"id": "todo_1", "state": "completed", "description": "إضافة نقطة النهاية GET /books/count التي تعيد عدد الكتب",
     "data": {"title": "إضافة نقطة النهاية GET /books/count التي تعيد عدد الكتب",
              "done_when": "طلب GET /books/count بيرجع 200 والجسم فيه مفتاح العدد بقيمة عدد الكتب اللي موجودة هلق، "
                           "ونقاط النهاية الموجودة بتشتغل زي ما كانت."}},
    {"id": "todo_2", "state": "failed", "description": "إضافة اختبار آلي لنقطة النهاية GET /books/count",
     "data": {"title": "إضافة اختبار آلي لنقطة النهاية GET /books/count",
              "done_when": "تشغيل مجموعة الاختبارات بينجح وفيها الاختبار الجديد اللي عن عدد الكتب، والاختبارات "
                           "الموجودة بتعدي بدون تغيير."}},
    {"id": "todo_3", "state": "completed", "description": "تحديث توثيق قائمة نقاط النهاية لتشمل عدد الكتب",
     "data": {"title": "تحديث توثيق قائمة نقاط النهاية لتشمل عدد الكتب",
              "done_when": "قائمة نقاط النهاية بالتوثيق بتذكر عدد الكتب جنب نقاط النهاية الموجودة."}},
]
PR_FILES = ["README.md", "app.py"]                      # what the pull request really changed
GATES = {"tests": "green", "static": "none", "test_command": "python -m pytest"}   # «6 passed» (the old tests)


def _plan(**states):
    out = []
    for t in PLAN:
        t = {**t, "data": dict(t["data"])}
        if t["id"] in states:
            t["state"] = states[t["id"]]
        out.append(t)
    return out


# ── the plan-step gate ───────────────────────────────────────────────────────────────────────────────────────────
def test_the_arabic_test_step_is_recognised():
    assert se.needs_of(PLAN[1])["test"] is True
    assert se.needs_of(PLAN[0])["test"] is False          # «existing endpoints keep working» is not a new test
    assert se.needs_of(PLAN[2])["test"] is False
    assert se.asks_for_new_test(REQUEST)


def test_exact_case_is_not_delivered():
    r = se.check(_plan(), PR_FILES, GATES)
    assert r["steps"] == se.RED
    assert [m["step"] for m in r["missing"]] == [2]
    why = r["missing"][0]["why"]
    assert "not done" in why and "no test file" in why
    line = se.summary(r)
    assert line.startswith("Plan steps: 2/3 delivered — NOT DONE: step 2")


def test_test_step_marked_completed_without_a_test_file_is_still_not_delivered():
    """Even if the step had been reported done (or «already does this»), no test file = not delivered."""
    r = se.check(_plan(todo_2="completed"), PR_FILES, GATES)
    assert r["steps"] == se.RED and r["missing"][0]["why"] == "asks for a new test, but no test file is in the change"


def test_with_the_test_file_the_plan_is_delivered():
    r = se.check(_plan(todo_2="completed"), PR_FILES + ["tests/test_app.py"], GATES)
    assert r["steps"] == se.GREEN
    assert se.summary(r).startswith("Plan steps: 3/3 delivered")


def test_a_failed_step_counts_once_a_repair_wrote_its_evidence():
    r = se.check(_plan(), PR_FILES + ["tests/test_books_count.py"], GATES)
    assert r["steps"] == se.GREEN


def test_a_failed_step_without_concrete_evidence_stays_not_done():
    plan = _plan(todo_3="failed")
    r = se.check(plan, PR_FILES + ["tests/test_app.py"], GATES)
    assert [m["step"] for m in r["missing"]] == [3] and "not done" in r["missing"][0]["why"]


def test_named_file_and_command_must_be_proven():
    todo = {"state": "completed", "description": "Document the endpoint",
            "data": {"title": "Document the endpoint",
                     "done_when": "docs/api.md lists GET /books/count and `python -m pytest` passes"}}
    assert se.check([todo], ["app.py"], GATES)["missing"][0]["why"].startswith("names docs/api.md")
    assert se.check([todo], ["docs/api.md"], GATES)["steps"] == se.GREEN
    r = se.check([todo], ["docs/api.md"], {**GATES, "tests": "not_run"})
    assert r["steps"] == se.RED and "did not run" in r["missing"][0]["why"]
    r = se.check([todo], ["docs/api.md"], {**GATES, "tests": "red"})
    assert "ran and failed" in r["missing"][0]["why"]


def test_a_file_the_step_keeps_unchanged_is_not_required():
    todo = {"state": "completed", "data": {"title": "x", "done_when": "app.py stays unchanged; README.md updated"}}
    assert se.named_files(todo["data"]["done_when"]) == ["README.md"]


def test_english_wording():
    assert se.asks_for_new_test("Add a regression test for the empty shelf")
    assert se.asks_for_new_test("All tests pass, including a new test for /books/count")
    assert se.asks_for_new_test("test_books_count passes")
    assert not se.asks_for_new_test("Existing tests keep passing")
    assert not se.asks_for_new_test("Add the endpoint; the existing tests pass")


def test_step_gate_reads_todo_state_from_the_spec(monkeypatch):
    monkeypatch.setattr(se, "changed_files", lambda cwd, base: list(PR_FILES))
    r = se.run("/nowhere", spec_id="spec_x", base_sha="abc", gates=GATES, list_todos=lambda sid: _plan())
    assert r["steps"] == se.RED and "NOT DONE: step 2" in r["summary"]


def test_off_switch(monkeypatch):
    monkeypatch.setenv("SQ_STEP_EVIDENCE", "off")
    assert se.run("/x", spec_id="s", base_sha="b")["steps"] == se.OFF


# ── the request-item check (the «2/2 delivered» line) ───────────────────────────────────────────────────────────
def _git(cwd, *a):
    subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@t"})


@pytest.fixture
def bookshelf(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "app.py").write_text('def handle(path):\n    if path == "/books":\n        return 200, {"books": BOOKS}\n')
    (tmp_path / "README.md").write_text("Endpoints: `GET /`, `GET /books`.\n")
    (tmp_path / "tests" / "test_app.py").write_text("def test_books():\n    assert handle('/books')[0] == 200\n")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=tmp_path, capture_output=True, text=True).stdout.strip()
    # the change the run made: app.py + README.md, no test
    (tmp_path / "app.py").write_text('def handle(path):\n    if path == "/books":\n        return 200, {"books": BOOKS}\n'
                                     '    if path == "/books/count":\n        return 200, {"count": len(BOOKS)}\n')
    (tmp_path / "README.md").write_text("Endpoints: `GET /`, `GET /books`, `GET /books/count`.\n")
    return str(tmp_path), base


def _items():
    # the model split the request into these two items; it filed «add a test» as a process item
    return rc.normalize_items([{"text": "أضف نقطة نهاية GET /books/count تعيد عدد الكتب", "kind": "code"},
                               {"text": "وأضف اختبارًا لها", "kind": "process"}])


def _lenient_judge(system, user, tool):
    """A judge that (like the run's) calls both items delivered, citing app.py lines."""
    return {"rows": [
        {"id": "R1", "delivered": True, "evidence": [{"file": "app.py", "line": 'if path == "/books/count":'}]},
        {"id": "R2", "delivered": True, "evidence": [{"file": "app.py", "line": 'return 200, {"count": len(BOOKS)}'}]},
    ]}


def test_add_a_test_is_a_code_item():
    assert [it["kind"] for it in _items()] == ["code", "code"]
    assert rc.normalize_items([{"text": "the existing test suite must keep passing", "kind": "process"}])[0][
        "kind"] == "process"


def test_requested_test_needs_a_test_file_in_the_change(bookshelf):
    cwd, base = bookshelf
    v = rc.verify(cwd, base, _items(), gates={"tests": "green", "static": "none"}, llm=_lenient_judge)
    status = {r["id"]: r["status"] for r in v["rows"]}
    assert status == {"R1": "done", "R2": "missing"}
    assert v["requirements"] == rc.RED
    line = rc.summary(v)
    assert line.startswith("Requested items: 1/2 delivered — MISSING:") and "2/2" not in line


def test_an_untouched_existing_test_file_is_not_evidence(bookshelf):
    cwd, base = bookshelf

    def judge(system, user, tool):
        r = _lenient_judge(system, user, tool)
        r["rows"][1]["evidence"] = [{"file": "tests/test_app.py", "line": "assert handle('/books')[0] == 200"}]
        return r
    v = rc.verify(cwd, base, _items(), gates={"tests": "green"}, llm=judge)
    assert {r["id"]: r["status"] for r in v["rows"]}["R2"] == "missing"


def test_a_new_test_file_delivers_the_item(bookshelf):
    cwd, base = bookshelf
    with open(os.path.join(cwd, "tests", "test_count.py"), "w") as f:
        f.write("def test_count():\n    assert handle('/books/count')[1]['count'] == len(BOOKS)\n")

    def judge(system, user, tool):
        r = _lenient_judge(system, user, tool)
        r["rows"][1]["evidence"] = [{"file": "tests/test_count.py",
                                     "line": "assert handle('/books/count')[1]['count'] == len(BOOKS)"}]
        return r
    v = rc.verify(cwd, base, _items(), gates={"tests": "green"}, llm=judge)
    assert v["requirements"] == rc.GREEN


# ── the verdict: draft, «NOT ready», with the reason ────────────────────────────────────────────────────────────
def _build_record(steps="red"):
    pf = PreflightResult(
        green=True, tests="green", static="none", requirements="red", pkg_import="none",
        tests_summary="Repo tests (python -m pytest): 6 passed — no new failures vs the base commit.",
        requirements_missing=["وأضف اختبارًا لها"],
        steps=steps,
        steps_missing=["step 2 «إضافة اختبار آلي لنقطة النهاية GET /books/count»: the step ended without its change "
                       "(not done); asks for a new test, but no test file is in the change"] if steps == "red" else [],
        gate_lines=["✅ Repo tests (python -m pytest): 6 passed — no new failures vs the base commit.",
                    "❌ Requested items: 1/2 delivered — MISSING: وأضف اختبارًا لها.",
                    "❌ Plan steps: 2/3 delivered — NOT DONE: step 2 «إضافة اختبار آلي لنقطة النهاية GET /books/count»: "
                    "the step ended without its change (not done); asks for a new test, but no test file is in the "
                    "change."])
    return {"verdict": "green", **gc.record_fields(pf)}


def test_steps_red_is_a_failed_gate():
    failed, nr = gc.gate_problems(_build_record())
    assert gc.GATE_STEPS in failed and gc.GATE_ITEMS in failed and not nr


def test_verdict_is_not_ready_with_the_reason(monkeypatch):
    monkeypatch.setattr(sg, "_local_host", lambda: True)
    url = "local://sample/bookshelf/pull/1"
    v = sg.evaluate(prs=[{"url": url, "project_id": "p1"}], builds={"p1": _build_record()}, ci={},
                    blockers=[], started_at=0, now=1)
    assert v["status"] == sg.CI_RED and v["positive"] is False
    assert gc.only_items_missing(v) == []                 # not «ready except…»: a plan step is not done
    msg = sg.customer_message(v, "ar")
    assert msg.startswith("⚠️ مش جاهز")
    assert "Plan steps: 2/3 delivered — NOT DONE: step 2" in msg
    assert "no test file" in msg
    en = sg.customer_message(v, "en")
    assert en.startswith("⚠️ NOT ready")


def test_same_run_with_the_test_is_verified(monkeypatch):
    monkeypatch.setattr(sg, "_local_host", lambda: True)
    rec = _build_record(steps="green")
    rec["requirements"] = "green"
    rec["requirements_missing"] = []
    v = sg.evaluate(prs=[{"url": "local://sample/bookshelf/pull/1", "project_id": "p1"}], builds={"p1": rec},
                    ci={}, blockers=[], started_at=0, now=1)
    assert v["status"] == sg.VERIFIED and v["positive"] is True
