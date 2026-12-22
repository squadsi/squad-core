"""2026-11-03 — Squad never writes tests unless the user explicitly asks.

Owner order (Alex, 06:55): the funnels project got 5 test-only steps nobody asked for
(es86 acmeAI#23, es96 v1#65, es100 v1#68, es106 v1#73, es109 acmeapp#61),
planned from Squad's own acceptance «measure» lines. Synthetic fixtures modelled on
the product's own step records (titles / briefs) — no customer code.
"""
from __future__ import annotations

import pytest

from initiatives import step_bounds as sb
from initiatives import test_guard as tg
from v2 import test_policy as tp

# the five steps of the report (product records: title + brief first sentence)
ACME_TEST_STEPS = [
    {"title": "اختبارات توليد لخمسة أنواع أكمي",
     "brief": "أضف اختبارات آلية تولّد فانلات لخمسة أنواع أكمي تجريبية وتتحقق من شكل الاستجابة "
              "وعدد الخطوات وصحة الروابط. الهدف أن تكشف أي انحراف في الشكل قبل النشر.",
     "repo": "Acme AI Project"},
    {"title": "Add Backend V1 integration tests for each Magic Block capability",
     "brief": "Add integration tests in Backend V1 that call the capability-typed generation and save "
              "endpoints for every capability in the catalog. Cover the tenant-scope rule.",
     "repo": "Backend V1"},
    {"title": "Add Backend V1 tests for broken-link and loop rejection on publish",
     "brief": "Add tests covering the two acceptance scenarios: a funnel with a missing next step is "
              "rejected. Use the existing Backend V1 test project.",
     "repo": "Backend V1", "depends_on": ["Validate funnel links on publish"]},
    {"title": "Add Backend V1 tests for the ordered step sequence",
     "brief": "Add integration tests in Backend V1 for the orderedStepIds field.", "repo": "Backend V1"},
    {"title": "Add 50-session navigation tests for order, repeats, and skips in Main App",
     "brief": "Add Angular unit tests that simulate 50 visitor sessions across different funnels. "
              "This is the test that backs the acceptance criterion P1-AC4.", "repo": "Main App"},
]
WORK_STEPS = [
    {"title": "Validate funnel links on publish", "brief": "Reject a funnel whose next step is "
     "missing or that loops; the error names the offending step.", "repo": "Backend V1"},
    {"title": "Return server-computed price from funnel payment endpoints and ignore client amounts",
     "brief": "In Backend V1, wire the price calculator into the checkout-intent, upsell-charge and "
              "order-bump endpoints. Any amount sent by the browser is ignored. Add integration tests "
              "showing that a tampered client amount does not change the charge.", "repo": "Backend V1",
     "depends_on": ["Add Backend V1 tests for broken-link and loop rejection on publish"]},
    {"title": "Add funnel editor course picker and custom amount input to the payment step",
     "brief": "Add a course picker and a custom amount input to the payment step editor.",
     "repo": "Main App"},
    {"title": "Deliver the 20-payment verification kit and runbook for the team to execute",
     "brief": "Produce the artifacts only: a Backend V1 test script that defines 20 payment scenarios, "
              "a rollback script for the new migration, and a runbook with an empty results table. "
              "The acceptance (zero difference across 20 test payments) is executed by the team.",
     "repo": "Backend V1"},
    {"title": "صفحة اختبارات الطلاب", "brief": "أضف صفحة يشوف فيها الطالب اختباراته ونتائجها.",
     "repo": "Main App"},
    {"title": "Add an A/B test variant of the funnel landing page", "brief": "Add a second variant "
     "of the landing page and split visitors 50/50.", "repo": "Main App"},
]


@pytest.fixture(autouse=True)
def _flag(monkeypatch):
    tg._CACHE.clear()


# ── the explicit request (the user's own words only) ─────────────────────

@pytest.mark.parametrize("text", [
    "add tests", "Please write unit tests for the checkout", "build it with unit tests",
    "اكتب tests للصفحة", "اكتب اختبارات للـ API", "ضيف تستات", "بدي unit tests",
    "اختبارات وحدة للحاسبة", "cover it with tests", "add integration tests too",
    "أصلح زر آبل باي مع اختبار شامل",
    # the user names a test file to change (live pytest #14853 run, 2026-12-22)
    "Extend testing/typing_checks.py with assert_type checks for a plain fixture.",
    "update tests/test_api.py for the new route", "put back the `testing/typing_checks.py` step",
])
def test_explicit_request_counts(text):
    assert tp.explicit_request(text)


@pytest.mark.parametrize("text", [
    "", "test it yourself", "I'll test it on staging", "make sure the existing tests still pass",
    "no tests please", "بدون tests", "بدون اختبارات", "ما بدي تستات", "بدي صفحة اختبارات للطلاب",
    "ضيف صفحة اختبارات", "it should pass the acceptance checks", "we use Stripe test mode",
    "how will you know it worked? 20 test payments match", "A/B test the landing page",
    "اختبار يدوي من العميل", "بدي اختبار شامل للطلاب بآخر الدورة",
    "Extend src/pytest/__init__.py with the new export", "update the README.md",
    "don't change tests/test_api.py",
])
def test_not_a_request(text):
    assert not tp.explicit_request(text)


def test_squad_written_acceptance_measure_is_not_a_request(monkeypatch):
    """Squad's acceptance «measure» lines are never the owner's words."""
    measure = ("Measure: add automated tests that generate funnels for 5 academy types and check "
               "the response shape (P1-AC2).")
    assert tp.explicit_request(measure)          # the words alone would read as a request …
    monkeypatch.setattr(tg, "owner_texts", lambda t, i: ["بدي فانلات لأنواع الأكمي",
                                                       "إي 3-5 خطوات"])
    assert tg.requested("tenant_7a7d587bffbc9085", "ini_sim") is False   # … but only HIS count
    assert tp.asked(measure + "\n\n" + tp.BUILDER_RULE) is False          # the brief's mark wins


def test_owner_explicit_ask_allows(monkeypatch):
    monkeypatch.setattr(tg, "owner_texts", lambda t, i: ["بدي الحاسبة", "اكتب tests للحاسبة"])
    assert tg.requested("tenant_7a7d587bffbc9085", "ini_sim2") is True
    specs, rep = tg.filter_specs([dict(s) for s in ACME_TEST_STEPS], True)
    assert len(specs) == 5 and not rep["dropped"]


# ── the Acme case: 5 test steps → 0 ─────────────────────────────────

def test_acme_five_test_steps_become_zero():
    every = [dict(s) for s in ACME_TEST_STEPS + WORK_STEPS]
    specs, rep = tg.filter_specs(every, False)
    titles = [s["title"] for s in specs]
    assert sorted(rep["dropped"]) == sorted(s["title"] for s in ACME_TEST_STEPS)
    assert not any(tp.is_test_only_step(s["title"], s["brief"]) for s in specs)
    assert titles == [s["title"] for s in WORK_STEPS]          # the real work stays
    price = next(s for s in specs if s["title"].startswith("Return server-computed"))
    assert "integration tests" not in price["brief"] and "ignored" in price["brief"]
    # a dependency on a dropped test step points at what IT depended on
    assert price["depends_on"] == ["Validate funnel links on publish"]
    kit = next(s for s in specs if "verification kit" in s["title"])
    assert "rollback script" in kit["brief"] and "runbook" in kit["brief"]   # team-run artifacts


def test_plan_filter_and_prompt_rule():
    plan = {"features": [{"milestones": [{"n": 1, "specs": [dict(s) for s in
                                                           ACME_TEST_STEPS + WORK_STEPS]},
                                          {"n": 2, "specs": []}]}]}
    out, rep = tg.filter_plan(plan, False)
    assert len(rep["dropped"]) == 5 and len(out["features"][0]["milestones"][0]["specs"]) == 6
    sys_ = tp.planner_system("You are Squad.")
    assert "TESTS ONLY ON REQUEST" in sys_ and tp.planner_system(sys_) == sys_
    assert tp.MARK_OFF in tg.brief_mark(False) and tp.MARK_ON in tg.brief_mark(True)


def test_greenfield_scaffold_has_no_test_setup_unless_asked():
    from initiatives import plan as pl
    no = pl.foundation_rules(False)
    assert no != pl.FOUNDATION_RULES and "NO test setup" in no and "passing test" not in no
    plan = {"features": [{"milestones": [{"n": 1, "specs": [
        {"title": "Project structure + README", "brief": "readme"},
        {"title": "CI workflow", "brief": "a .github/workflows pipeline running lint"}]}]}]}
    assert pl.foundation_problems(plan, tests=False) == []
    assert pl.foundation_problems(plan) and "tests" in pl.foundation_problems(plan)[0]


# ── step bounds: a PR with test files nobody asked for is NOT done ───────

CHANGES = [{"filename": "ACA.API/Controllers/FunnelPaymentsController.cs", "status": "modified",
            "patch": "+ var amount = calc.Price(step);"},
           {"filename": "ACA.Tests/Funnels/PriceCalculatorTests.cs", "status": "added",
            "patch": "+ [Fact] public void X() {}"}]


def test_bounds_violation_tests_not_requested():
    b = {"repos": ["Backend V1"], "kinds": ["endpoint", "test"], "routes": [], "tests_ok": False}
    v = sb.check_changes({"id": 1, "title": "price"}, b, "Backend V1", "https://github.com/a/v1/pull/9",
                         CHANGES, [])
    tv = [x for x in v if x["check"] == tp.VIOLATION]
    assert len(tv) == 1 and "PriceCalculatorTests.cs" in tv[0]["en"] and tv[0]["ar"]
    en, ar = sb.bounds_card("price", tv, project="Funnels")
    assert "PriceCalculatorTests.cs" in en and "اختبارات" in ar


def test_bounds_no_violation_when_asked_or_unknown():
    for ok in (True, None):
        b = {"repos": ["Backend V1"], "kinds": ["endpoint", "test"], "routes": [], "tests_ok": ok}
        v = sb.check_changes({"id": 1, "title": "p"}, b, "Backend V1", "u", CHANGES, [])
        assert not [x for x in v if x["check"] == tp.VIOLATION]


@pytest.mark.parametrize("path,want", [
    ("src/app/payment/payment.component.spec.ts", True), ("ACA.Tests/FooTests.cs", True),
    ("tests/test_price.py", True), ("src/__tests__/a.tsx", True), ("pkg/price_test.go", True),
    ("jest.config.ts", True), ("FooTests.cs", True), ("src/test.ts", True),
    ("src/app/payment/payment.component.ts", False), ("Contests.cs", False),
    ("src/latest/a.ts", False), ("ACA.API/Controllers/TestimonialsController.cs", False),
    ("docs/testing-guide.md", False), ("src/attestation.py", False),
])
def test_is_test_path(path, want):
    assert tp.is_test_path(path) is want


# ── the builder: write_file refuses test files when not asked ────────────

def test_builder_write_guard_and_run_decision(monkeypatch):
    assert tp.write_block("src/a.spec.ts", {"tests_ok": False}).startswith("⛔ BLOCKED")
    assert tp.write_block("src/a.ts", {"tests_ok": False}) == ""
    assert tp.write_block("src/a.spec.ts", {"tests_ok": True}) == ""
    assert tp.requested_for_spec("", "brief …\n" + tp.BUILDER_RULE) is False
    assert tp.requested_for_spec("", "brief …\n" + tp.BUILDER_RULE_ON) is True
    import db
    monkeypatch.setattr(db, "fetch_one", lambda q, a=None: {
        "tenant_id": "t", "user_message": "fix the checkout and add unit tests", "initiative_id": None})
    assert tp.requested_for_spec("spec_1", "") is True                 # a normal request that asked
    monkeypatch.setattr(db, "fetch_one", lambda q, a=None: {
        "tenant_id": "t", "user_message": "fix the checkout total", "initiative_id": None})
    assert tp.requested_for_spec("spec_2", "") is False


def test_claude_runner_write_file_is_guarded(tmp_path):
    import claude_runner as cr
    bctx = cr._new_build_context()
    bctx.update(tests_ok=False, user_task="fix the price")
    r = cr._exec_tool("write_file", {"path": "src/price.spec.ts", "content": "x"}, str(tmp_path), bctx)
    assert r.startswith("⛔ BLOCKED") and not (tmp_path / "src/price.spec.ts").exists()


def test_spec_generator_gate_uses_policy():
    from v2.agents import spec_generator as sg
    assert sg._user_asked_for_tests("make the funnel faster") is False
    assert sg._user_asked_for_tests("بدي صفحة اختبارات للطلاب") is False   # an exam page
    assert sg._user_asked_for_tests("add tests for the calculator") is True
    assert sg._user_asked_for_tests("Add tests …\n" + tp.BUILDER_RULE) is False


def test_autofix_and_diag_rules_never_add_tests():
    from v2 import prior_attempts  # noqa: F401 — imports clean
    from v2.runtime_diag import report
    for o in ("fixed_verified", "partially_fixed", "confirmed"):
        txt = report.prompt_block({"outcome": o, "test_file": {"path": "a.spec.ts", "content": "t"},
                                   "diff": "x", "root_cause": "rc", "remaining": "r"})
        assert "add exactly this test" not in txt and "writes a test that reproduces" not in txt


# ── dispatch: the last net (product path, actor = system) ────────────────

def test_on_dispatch_skips_test_only_step_and_strips_others(monkeypatch):
    from initiatives import execution, plan_store
    ev, upd, sk = [], [], []
    monkeypatch.setattr(tg, "requested", lambda t, i: False)
    monkeypatch.setattr(plan_store, "event", lambda e, k, d: ev.append((k, d)))
    monkeypatch.setattr(plan_store, "update_epic_spec", lambda t, i, **f: upd.append((i, f)))
    monkeypatch.setattr(execution, "mark_skipped", lambda t, i, b: sk.append((i, b)) or "skipped")
    ini = {"id": "ini_sim"}
    es122 = {"id": 122, "epic_id": 7, "status": "planned",
             "title": "Add Main App acceptance checks that the shown price matches the server amount",
             "brief": "Add automated Main App tests that mock the Backend V1 responses."}
    r = tg.on_dispatch("tenant_7a7d587bffbc9085", ini, es122)
    assert r["action"] == "skipped" and sk and sk[0][0] == 122
    assert (sb.EV_RELEASED, {"epic_spec": 122, "question": "", "by": "system",
                             "how": tp.VIOLATION, "spec_id": None}) in ev   # no dependants card
    es = dict(WORK_STEPS[1], id=119, epic_id=7)
    r = tg.on_dispatch("tenant_7a7d587bffbc9085", ini, es)
    assert r["action"] == "stripped" and "integration tests" not in r["brief"]
    assert upd and upd[-1][0] == 119 and any(k == tg.EV_STRIPPED for k, _ in ev)
    es = dict(WORK_STEPS[2], id=120, epic_id=7)
    assert tg.on_dispatch("tenant_7a7d587bffbc9085", ini, es)["action"] == "none"


def test_on_dispatch_untouched_when_asked(monkeypatch):
    monkeypatch.setattr(tg, "requested", lambda t, i: True)
    es = dict(ACME_TEST_STEPS[1], id=96, epic_id=7)
    assert tg.on_dispatch("t", {"id": "i"}, es)["action"] == "none"


def test_prepare_brief_carries_the_mark(monkeypatch):
    """The dispatched brief (= the spec's user message) carries the decision."""
    from initiatives import execution
    assert tp.MARK_OFF in tg.brief_mark(False)
    assert "test_guard.brief_mark" in __import__("inspect").getsource(execution.prepare)
