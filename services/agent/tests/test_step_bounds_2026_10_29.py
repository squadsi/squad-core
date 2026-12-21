"""Phase 5 "step boundaries" (2026-10-29, Acme Funnels forensics §2.3–2.4, §2.8, §5.4).

16 each step stays in its repo + deliverable kind (split-time bounds, PR-open hold, completion
check, «هالخطوة عملت شغل خطوة تانية»), 17 a skipped / failed step holds its dependants
(ONE card), 18 no zombie PRs / dead code (janitor, goal hygiene, delete verified)."""
import asyncio
import json

import pytest

from initiatives import step_bounds as sb

FB, FF = "FunnelsBack", "Funnels Front"
U = "https://github.com/Acme/{}/pull/{}"


def _patch(name, method, path, file):
    return {"filename": file, "status": "added", "additions": 20, "deletions": 0,
            "patch": f"@@\n+    app.Map{method}(\"{path}\", async (HttpContext c) => Results.Ok());\n"}


def step(i, title, repo=FB, brief="", deps=(), status="planned", prs=(), spec="spec_x"):
    return {"id": i, "epic_id": 27, "phase_id": 49, "title": title, "repo": repo, "brief": brief,
            "depends_on": list(deps), "status": status, "pr_urls": list(prs), "spec_id": spec}


S66 = step(66, "FunnelsBack: POST generate first page orchestration",
           brief="Expose POST /funnels/{id}/generate-page in FunnelsBack. It reads the funnel.",
           status="merged", prs=[U.format("funnelsback", 16)])
S67 = step(67, "FunnelsBack: academyId isolation tests for create and generate",
           brief="Add integration tests showing that create and generate-page are scoped.",
           deps=[S66["title"]], status="pr_open", prs=[U.format("funnelsback", 17)])
S72 = step(72, "FunnelsBack: compose-step proxy to AI Project without saving",
           brief="Add a POST endpoint in FunnelsBack that sends the step to the AI Project.",
           status="skipped", prs=[])
S73 = step(73, "FunnelsBack: save composed step endpoint through V1",
           brief="Add a PUT endpoint in FunnelsBack that takes an accepted composed page.",
           deps=[S72["title"]], status="merged", prs=[U.format("funnelsback", 22)])
S74 = step(74, "FunnelsBack: academyId isolation tests for step and compose endpoints",
           brief="Add integration tests that prove a caller cannot list, add, compose or save.",
           deps=[S73["title"]])
S76 = step(76, "Funnels Front: AI edit step dialog with preview before save", repo=FF,
           brief="The dialog calls the compose-step endpoint of FunnelsBack.", deps=[S72["title"]])
S77 = step(77, "Funnels Front: save edited step and persist after reopen", repo=FF,
           brief="Connect the Save button in the step edit dialog to the save endpoint.",
           deps=[S73["title"], S76["title"]], status="pr_open",
           prs=[U.format("funnelsback", 24), U.format("funnelsfront", 12)])
S75 = step(75, "Funnels Front: funnel detail page with ordered step list", repo=FF,
           brief="Add a funnel detail route.")


@pytest.fixture
def events(monkeypatch):
    """In-memory epic_events + epic_specs (plan_store / DB never touched)."""
    from initiatives import plan_store
    ev: list = []

    def event(epic_id, kind, data):
        ev.append({"epic_id": epic_id, "kind": kind, "data_json": json.loads(json.dumps(data)),
                   "ts": None})

    def events_for(ids, kind):
        ids = {int(i) for i in ids}
        return [e for e in ev if e["kind"] == kind and int(e["epic_id"]) in ids]
    monkeypatch.setattr(plan_store, "event", event)
    monkeypatch.setattr(plan_store, "events_for", events_for)
    return ev


# ── 16: bounds at split time ─────────────────────────────────────────────

def test_kinds_tests_step_is_tests_only():
    assert sb.kinds_of(S67["title"], S67["brief"], FB) == ["test"]
    assert sb.kinds_of(S74["title"], S74["brief"], FB) == ["test"]      # "…compose endpoints"
    assert "endpoint" in sb.kinds_of(S66["title"], S66["brief"], FB)
    assert "endpoint" in sb.kinds_of(S72["title"], S72["brief"], FB)
    assert "client" in sb.kinds_of("FunnelsBack: AI Project client for generate-page",
                                   "Add an HTTP client in FunnelsBack that calls the endpoint.", FB)
    assert "endpoint" not in sb.kinds_of("FunnelsBack: AI Project client for generate-page",
                                         "Add an HTTP client that calls the generate endpoint.", FB)
    assert sb.kinds_of(S77["title"], S77["brief"], FF)[0] == "ui"
    assert sb.kinds_of("حذف قاعدة القمعات الخاصة من FunnelsBack", "حذف أي DbContext", FB)[0] == \
        "delete"
    assert sb.kinds_of("FunnelsBack: sandbox test-academy configuration and runbook", "", FB) == \
        ["any", "test"]                                                   # not a tests step
    assert sb.kinds_of("Funnels Front: end-to-end test of the full flow", "", FF) == ["test"]


def test_bounds_routes_and_brief_block():
    b = sb.bounds_for(S66)
    assert b["repos"] == [FB] and ["POST", "/funnels/{}/generate-page"] in b["routes"]
    blk = sb.brief_block(sb.bounds_for(S67))
    assert "Work ONLY in: FunnelsBack" in blk and "tests only" in blk
    assert "STEP BOUNDS" in sb.brief_block(sb.bounds_for(S77))


def test_spec_rows_record_bounds_at_split_time(monkeypatch):
    from initiatives import plan_store
    calls = []

    class Cur:
        def execute(self, sql, args=()):
            calls.append((sql, args))

        def fetchone(self):
            return {"id": 501}
    n = plan_store._spec_rows(Cur(), epic_id=27, phase_id=49, specs=[
        {"title": S67["title"], "repo": FB, "brief": S67["brief"]}])
    assert n == 1
    ev = [a for s, a in calls if "epic_events" in s]
    assert ev and ev[0][1] == sb.EV_BOUNDS
    data = json.loads(ev[0][2])
    assert data["epic_spec"] == 501 and data["kinds"] == ["test"] and data["repos"] == [FB]


def test_scope_block_says_skipped_is_not_built():
    from initiatives import plan
    out = plan.scope_block(S77, [S72, S73, S76, S77])
    assert "SKIPPED by the decision-maker — NOT built" in out
    sk = out.split("SKIPPED")[1]
    assert S72["title"] in sk
    assert S72["title"] not in out.split("Already done")[-1].split("SKIPPED")[0] or \
        "Already done" not in out


# ── 16: the diff is checked ──────────────────────────────────────────────

def test_tests_step_with_other_steps_endpoint():
    ch = [_patch("e", "Post", "/funnels/{id}/generate-page",
                 "src/FunnelsBack.Api/Funnels/FunnelsGeneratePageEndpoint.cs"),
          {"filename": "tests/FunnelsBack.Api.Tests/AcademyIsolationTests.cs", "status": "added",
           "patch": "+[Fact]\n+public void X() {}\n"}]
    v = sb.check_changes(S67, sb.bounds_for(S67), FB, S67["pr_urls"][0], ch, [S66, S67, S72])
    assert [x["check"] for x in v] == ["other_step"] and v[0]["other"] == 66
    en, ar = sb.bounds_card(S67["title"], v)
    assert "هالخطوة عملت شغل خطوة تانية" in ar and "funnelsback#17" in ar
    assert "Also recorded on" in en and S66["title"] in en


def test_tests_step_with_unplanned_endpoint_is_kind_violation():
    ch = [_patch("e", "Get", "/funnels/{id}/stats", "src/Api/StatsEndpoint.cs")]
    v = sb.check_changes(S67, sb.bounds_for(S67), FB, "u", ch, [S66, S67])
    assert v and v[0]["check"] == "kind" and "tests step added the endpoint" in v[0]["en"]


def test_endpoint_in_test_files_is_fine():
    ch = [{"filename": "tests/Api.Tests/FakeV1Handler.cs", "status": "added",
           "patch": "+ app.MapPost(\"/v1/funnels\", () => 1);\n"}]
    assert sb.check_changes(S67, sb.bounds_for(S67), FB, "u", ch, [S66, S67]) == []


def test_front_step_pr_in_back_repo_and_skipped_step_work():
    ch = [_patch("e", "Post", "/funnels/{id}/steps/{stepId}/compose",
                 "src/FunnelsBack.Api/Funnels/FunnelsStepsComposeEndpoint.cs")]
    v = sb.check_changes(S77, sb.bounds_for(S77), FB, S77["pr_urls"][0], ch,
                         [S72, S73, S76, S77])
    checks = {x["check"]: x for x in v}
    assert "repo" in checks and "other_step" in checks
    assert checks["other_step"]["other"] == 72 and checks["other_step"]["skipped"]
    assert "اللي تخطّيناها" in checks["other_step"]["ar"]


def test_own_endpoint_is_fine_and_missing_endpoint_flagged():
    ch = [_patch("e", "Post", "/funnels/{id}/generate-page", "src/Funnels/GenerateEndpoint.cs")]
    assert sb.check_changes(S66, sb.bounds_for(S66), FB, "u", ch, [S66, S67]) == []
    client_only = [{"filename": "src/Integration/V1/BackendV1Client.cs", "status": "modified",
                    "patch": "+ public Task SavePageAsync() => null;\n"}]
    m = sb.missing_deliverable(S66, sb.bounds_for(S66), client_only)
    assert m and m[0]["check"] == "missing" and "/funnels/{}/generate-page" in m[0]["en"]
    assert sb.missing_deliverable(S66, sb.bounds_for(S66), ch) == []
    en, ar = sb.bounds_card(S66["title"], m)
    assert "خطوة ما خلصت" in ar and "مش موجود فيه" in ar   # 2026-11-02 shared layout


def test_put_save_endpoint_matched_by_name():
    ch = [_patch("e", "Put", "/funnels/{id}/steps/{stepId}",
                 "src/FunnelsBack.Api/Funnels/FunnelsStepsSaveEndpoint.cs")]
    v = sb.check_changes(S74, sb.bounds_for(S74), FB, "u", ch, [S73, S74])
    assert v and v[0]["check"] == "other_step" and v[0]["other"] == 73


def _fake_db(monkeypatch, row):
    class DB:
        def fetch_one(self, sql, args=()):
            return dict(row)

        def execute(self, sql, args=()):
            return 1
    monkeypatch.setattr(sb, "_db", lambda: DB())


def test_pr_hold_other_repo_is_held_and_recorded(events, monkeypatch):
    _fake_db(monkeypatch, {**S77, "tenant_id": "t", "initiative_id": "i"})
    err = sb.pr_hold(77, {"name": FB, "id": "proj_fb"})
    from initiatives.gate_guard import HELD_PREFIX, is_held
    assert err.startswith(HELD_PREFIX) and is_held(err) and "Funnels Front" in err
    assert [e["kind"] for e in events] == [sb.EV_PR_HELD]
    sb.pr_hold(77, {"name": FB})
    assert len(events) == 1                                      # recorded once
    assert sb.pr_hold(77, {"name": FF}) == ""                    # its own repo opens
    events.append({"epic_id": 27, "kind": sb.EV_EXCEPTION, "ts": None,
                   "data_json": {"epic_spec": 77, "key": "repo:funnelsback"}})
    assert sb.pr_hold(77, {"name": FB}) == ""                    # ✅ explicit exception


def test_gate_guard_passes_project(monkeypatch):
    from initiatives import gate_guard, halt
    monkeypatch.setattr(halt, "epic_halted", lambda e, **k: "")
    monkeypatch.setattr(gate_guard, "blocking_for_epic", lambda e, *_a: [])
    seen = {}

    def hold(es_id, project):
        seen.update(es=es_id, project=project)
        return "held: step bounds"
    monkeypatch.setattr(sb, "pr_hold", hold)
    got = asyncio.run(gate_guard.open_pr_gated(lambda **k: None, session={"phone": "epic:27:77"},
                                               project={"name": FB}))
    assert got == ("", "held: step bounds") and seen == {"es": 77, "project": {"name": FB}}


def test_on_finished_blocks_and_tells_the_other_step(events, monkeypatch):
    from initiatives import approvals, constraints
    asked, blocked = [], []

    async def ask(**kw):
        asked.append(kw)
        return 900

    async def block(tid, ini, es, viol, en, ar, *, ask=True, extra=None):
        blocked.append((es["id"], en, ar))
        return {"held": True}
    monkeypatch.setattr(approvals, "ask_open_question", ask)
    monkeypatch.setattr(constraints, "block_step", block)
    monkeypatch.setattr(constraints, "_repo_of_pr", lambda t, u, d: FB)
    ch = {S67["pr_urls"][0]: [_patch("e", "Post", "/funnels/{id}/generate-page",
                                     "src/Funnels/FunnelsGeneratePageEndpoint.cs")]}
    out = asyncio.run(sb.on_finished("t", {"id": "ini"}, S67, [S66, S67], fetch=ch.get))
    assert out["held"] and blocked[0][0] == 67 and len(asked) == 1
    assert sb.SNAP_KEY in asked[0]["snapshot_extra"]
    assert "هالخطوة عملت شغل خطوة تانية" in asked[0]["question_ar"]
    kinds = [e["kind"] for e in events]
    assert sb.EV_CHECKED in kinds and sb.EV_ELSEWHERE in kinds
    other = next(e for e in events if e["kind"] == sb.EV_ELSEWHERE)["data_json"]
    assert other["epic_spec"] == 66 and other["in_step"] == 67
    again = asyncio.run(sb.on_finished("t", {"id": "ini"}, S67, [S66, S67], fetch=ch.get))
    assert again == {"held": False} and len(asked) == 1          # once per PR set
    assert sb.merge_allowed(S67)


def test_card_kinds_and_labels():
    from chat import cards
    q = {"source": "question:x", "subject_kind": "epic_spec"}
    assert cards.decision_kind({**q, "raci_snapshot": {"bounds_hold": {"violations": [1]}}}) == "spec_fix"
    assert cards.decision_kind({**q, "raci_snapshot": {"dependants_hold": {"held": [1]}}}) == "spec_hold"
    labels = [b.label for b in cards.BUTTONS["spec_hold"]]
    assert labels == ["🔁 Retry the step", "✏️ Re-plan", "⏭️ Skip these too"]
    assert all(lb in cards.AR_LABELS for lb in labels)
    from chat import actions
    assert actions.command_for("spec_hold", "skip", "ini", 5) == ("answer", "ini 5 skip")
    assert actions.command_for("spec_hold", "retry", "ini", 5) == ("answer", "ini 5 retry")


# ── 17: a skipped step holds its dependants ──────────────────────────────

def _goal3():
    return [S66, S72, dict(S73, status="planned", pr_urls=[]), S74, S75, S76,
            dict(S77, status="planned", pr_urls=[]),
            step(80, "FunnelsBack: stable error contract for AI Project and V1 failures",
                 brief="Return a stable error when the compose-step call fails.")]


def test_dependants_explicit_transitive_consumer():
    deps = {d["id"]: d["why"] for d in sb.dependants(S72, _goal3())}
    assert deps[73] == "explicit" and deps[76] == "explicit"
    assert deps[74] == "transitive" and deps[77] == "transitive"
    assert deps[80] == "consumer"                                  # mentions compose-step
    assert 75 not in deps and 66 not in deps


def test_dependants_capability():
    s = step(90, "Back: export report endpoint", status="skipped")
    o = step(91, "Front: export report button", repo=FF, brief="Add a button.")
    assert sb.dependants(s, [s, o]) == [{"id": 91, "title": o["title"], "why": "capability"}]


def test_hold_dependants_one_card_then_released(events, monkeypatch):
    from initiatives import approvals
    asked = []

    async def ask(**kw):
        asked.append(kw)
        return 951
    monkeypatch.setattr(approvals, "ask_open_question", ask)
    steps = _goal3()
    out = asyncio.run(sb.hold_dependants("t", {"id": "ini"}, S72, steps, "skipped"))
    assert set(out["held"]) >= {73, 74, 76, 77, 80} and len(asked) == 1
    assert sb.DEP_KEY in asked[0]["snapshot_extra"]
    assert "فوقّفت" in asked[0]["question_ar"] and "🔁" in asked[0]["question_ar"]
    assert sb.held_ids(steps) >= {77}
    assert S72["title"].lower() in sb.unreleased_skips(steps)
    again = asyncio.run(sb.hold_dependants("t", {"id": "ini"}, S72, steps, "skipped"))
    assert again.get("already") and len(asked) == 1                # ONE card
    events.append({"epic_id": 27, "kind": sb.EV_RELEASED, "ts": None,
                   "data_json": {"epic_spec": 72, "question": "951", "spec_id": "spec_x"}})
    assert sb.held_ids(steps) == set() and sb.unreleased_skips(steps) == set()
    third = asyncio.run(sb.hold_dependants("t", {"id": "ini"}, S72, steps, "skipped"))
    assert third.get("decided") and len(asked) == 1                # never re-asked


def test_dependants_answers(events, monkeypatch):
    from initiatives import execution, plan_store, store
    db = {72: dict(S72, status="failed"), 77: dict(S77, status="planned"),
          73: dict(S73, status="planned")}
    upd, skipped, sql = [], [], []
    monkeypatch.setattr(plan_store, "epic_spec", lambda t, i: db.get(int(i)))
    monkeypatch.setattr(plan_store, "update_epic_spec", lambda t, i, **f: upd.append((i, f)))
    monkeypatch.setattr(execution, "mark_skipped", lambda t, i, b: skipped.append(i) or "skipped")
    monkeypatch.setattr(store, "_load", lambda v: v)

    class DB:
        def execute(self, s, a=()):
            sql.append((s, a))
            return 1
    monkeypatch.setattr(sb, "_db", lambda: DB())
    q = {"id": 951, "subject_key": "72",
         "raci_snapshot": {sb.DEP_KEY: {"how": "failed", "held": [73, 77]}}}
    assert sb.on_answer("t", "ini", q, "retry", "u") == {"dependants": "retry", "epic_spec": 72}
    assert upd[-1] == (72, {"status": "planned", "spec_id": None})
    r = sb.on_answer("t", "ini", q, "skip", "u")
    assert r["dependants"] == "skipped" and skipped == [72, 73, 77]
    skipped.clear()
    r = sb.on_answer("t", "ini", q, "اعمل الحفظ والتعديل بخطوة وحدة", "u")
    assert r["dependants"] == "replan" and skipped == [72]
    assert any("checkin_state = NULL" in s for s, _a in sql)
    note = sb.replan_note({"id": 49, "epic_id": 27})
    assert "NOT built" in note and "بخطوة وحدة" in note
    assert sb.on_answer("t", "ini", {"subject_key": "72", "raci_snapshot": {}}, "skip", "u") \
        is None


def test_bounds_accept_is_an_exception(events, monkeypatch):
    from initiatives import plan_store, store
    monkeypatch.setattr(plan_store, "epic_spec", lambda t, i: dict(S77, status="blocked"))
    monkeypatch.setattr(plan_store, "record_note", lambda **k: 1)
    monkeypatch.setattr(store, "_load", lambda v: v)
    _fake_db(monkeypatch, {})
    q = {"id": 5, "subject_key": "77", "raci_snapshot": {sb.SNAP_KEY: {"violations": [
        {"check": "repo", "repo": FB}]}}}
    assert sb.on_answer("t", "ini", q, "retry", "u") is None       # 🔧 → default path
    assert sb.on_answer("t", "ini", q, "accept", "u") == {"bounds_exception": 77}
    keys = {e["data_json"]["key"] for e in events if e["kind"] == sb.EV_EXCEPTION}
    assert keys == {"accept", "repo:funnelsback"}


# ── 18a: superseded PRs closed (ours only) ───────────────────────────────

OPEN = [
    {"number": 18, "html_url": U.format("funnelsback", 18), "user": "squadcodeai[bot]",
     "head": "squadcode/20261029-092950-v1_save_page_client", "repo": "acme/funnelsback"},
    {"number": 19, "html_url": U.format("funnelsback", 19), "user": "squadcodeai[bot]",
     "head": "squadcode/20261029-100003-funnels_generate_page_route",
     "repo": "acme/funnelsback"},
    {"number": 1, "html_url": U.format("funnelsfront", 1), "user": "squadcodeai[bot]",
     "head": "squadcode/20261026-092401-funnels_front_workspace", "repo": "acme/funnelsfront"},
    {"number": 30, "html_url": U.format("funnelsback", 30), "user": "alex",
     "head": "feature/mine", "repo": "acme/funnelsback"},
    {"number": 31, "html_url": U.format("funnelsback", 31), "user": "squadcodeai[bot]",
     "head": "hotfix/x", "repo": "acme/funnelsback"},
]
BR = {"squadcode/20261029-092950-v1_save_page_client": 66,
      "squadcode/20261029-100003-funnels_generate_page_route": 67}


def test_zombies_ours_only_and_why():
    steps = [S66, dict(S67, status="merged")]
    z = {x["number"]: x for x in sb.zombies(OPEN, steps, BR)}
    # 2026-11-01 (owner): a PR linked to NO step of the project (funnelsfront#1) no
    # longer counts unless it is the project's own / touches the goal's files
    assert set(z) == {18, 19}                        # never someone else's / non-squadcode branch
    assert z[18]["step"] == 66 and "second PR on the branch" in z[18]["why"]
    url1 = next(p["html_url"] for p in OPEN if p["number"] == 1)
    z = {x["number"]: x for x in sb.zombies(OPEN, steps, BR, {url1: "a PR of this project"})}
    assert set(z) == {18, 19, 1} and z[1]["step"] is None and z[1]["why"] == "a PR of this project"


def test_supersede_plan_needs_a_replacement():
    old = U.format("funnelsback", 40)
    prs = OPEN + [{"number": 40, "html_url": old, "user": "squadcodeai[bot]",
                   "head": "squadcode/a", "repo": "acme/funnelsback"},
                  # 2026-11-03 the replacement must be open to close #40
                  {"number": 41, "html_url": U.format("funnelsback", 41), "user": "squadcodeai[bot]",
                   "head": "squadcode/b", "repo": "acme/funnelsback"}]
    redone = dict(S73, status="pr_open", pr_urls=[U.format("funnelsback", 41)], _superseded=[old])
    plan = {p["number"]: p for p in sb.supersede_plan([S66, redone], prs, BR)}
    assert plan[40]["replacement"].endswith("/41") and plan[40]["why"] == "the step was redone"
    assert plan[18]["replacement"].endswith("/16")
    assert 1 not in plan and 30 not in plan and 31 not in plan     # no replacement / not ours
    c = sb.close_comment(plan[40], S73["title"])
    assert "superseded by https://github.com/Acme/funnelsback/pull/41" in c


def test_is_ours():
    assert sb.is_ours({"user": "squadcodeai[bot]", "head": "squadcode/x"})
    assert not sb.is_ours({"user": "squadcodeai[bot]", "head": "main"})
    assert not sb.is_ours({"user": "someone", "head": "squadcode/x"})


# ── 18b: hygiene ─────────────────────────────────────────────────────────

FILES = {
    "src/Api/V1Client/FunnelsV1Client.cs": "[Obsolete]\npublic class FunnelsV1Client {}\n" * 3,
    "src/Api/Integration/V1/AiFunnelClient.cs": "[Obsolete]\ninternal sealed class AiFunnelClient {}",
    "src/Api/Integration/V1/BackendV1Client.cs": "public sealed class BackendV1Client {}\n",
    "src/Api/Integration/AiProject/AiProjectClient.cs": "public class AiProjectClient {}\n",
    "src/Api/Data/FunnelsDbContext.cs": "public class FunnelsDbContext {}\n",
    "src/Api/Unused.cs": "public class Lonely {}\n",
    "src/Api/Program.cs": "var c = new BackendV1Client(); var a = new AiProjectClient();\n",
    "src/Api/Api.csproj": "<ItemGroup><Compile Remove=\"Data/**\" /></ItemGroup>",
    "tests/Api.Tests/FunnelsV1ClientTests.cs": "new FunnelsV1Client(); new Lonely();",
}
NAMES = ["Acme AI Project", "Acme Backend V1", "Acme Main App", "Auth Server",
         "FunnelsBack", "Funnels Front", "Acme Landing Page", "Acme Python Backend V2"]


def test_duplicate_clients_per_system():
    al = sb.system_aliases(NAMES, own=[FB, FF])
    assert al["Acme Backend V1"] == ("v1",) and al["Acme AI Project"] == ("ai", "project")
    d = sb.duplicate_clients(FILES, al)
    assert len(d) == 1 and d[0]["system"] == "Acme Backend V1"
    assert {c["class"] for c in d[0]["clients"]} == {"FunnelsV1Client", "AiFunnelClient",
                                                     "BackendV1Client"}


def test_dead_code():
    dead = {d["file"]: d["why"] for d in sb.dead_code(FILES, list(FILES))}
    assert dead["src/Api/Data/FunnelsDbContext.cs"] == "excluded from the build"
    assert dead["src/Api/V1Client/FunnelsV1Client.cs"] == "marked obsolete"
    assert dead["src/Api/Unused.cs"].startswith("nothing references Lonely")  # tests don't count
    assert "src/Api/Integration/V1/BackendV1Client.cs" not in dead


def test_hygiene_verdict_and_card():
    rep = sb.hygiene_report([S66], OPEN, BR, {"acme/funnelsback": FILES},
                            {"acme/funnelsback": list(FILES)},
                            sb.system_aliases(NAMES, own=[FB, FF]),
                            [{"id": 54, "title": "حذف قاعدة القمعات", "verified": False}],
                            {next(p["html_url"] for p in OPEN if p["number"] == 1):
                             "it changes the goal's files (src/app.ts)"})
    v = sb.hygiene_verdict(rep, max_dead=150)
    assert not v["ok"] and len(v["reasons"]) == 3     # zombies, duplicates, delete (dead < 150)
    ar = sb.hygiene_lines(rep, "ar")
    assert "الهدف مش خالص" in ar and "عملاء لنفس النظام" in ar and "funnelsfront#1" in ar
    clean = sb.hygiene_report([], [], {}, {}, {}, {})
    assert sb.hygiene_verdict(clean)["ok"]


def test_judge_done_capped_by_hygiene(monkeypatch):
    from initiatives import flag, gates

    class J:
        @staticmethod
        def decide(*a, **k):
            return {"verdict": "yes", "confidence": 0.9}
    monkeypatch.setattr(flag, "is_active", lambda t: True)
    monkeypatch.setattr(gates, "_spec_states", lambda m: {})
    monkeypatch.setattr(gates, "done_cap", lambda run, st: "")
    out = gates.judge_done("t", "i", {"specs": []}, J, {"verdict": "passed"},
                           {"verdict": {"ok": False, "reasons": ["4 open Squad PR(s)"]}})
    assert out["verdict"] == "no" and out["capped_by"].startswith("hygiene")


# ── 18c: a delete step is verified by the diff ───────────────────────────

S54 = step(54, "حذف قاعدة القمعات الخاصة من FunnelsBack",
           brief="حذف أي DbContext وconnection string وmigrations للقمعات داخل FunnelsBack.",
           status="pr_open", prs=[U.format("funnelsback", 7)])


def test_delete_not_verified_when_only_marked_obsolete():
    ch = [{"filename": "src/Api/Program.cs", "status": "modified",
           "patch": "-builder.Services.AddDbContext<FunnelsDbContext>();\n"},
          {"filename": "src/Api/appsettings.json", "status": "modified",
           "patch": "-  \"ConnectionStrings\": {\n-    \"Funnels\": \"x\"\n-  },\n"}]
    head = ["src/Api/Data/FunnelsDbContext.cs", "src/Api/Migrations/2026_Init.cs",
            "src/Api/appsettings.json"]
    r = sb.delete_verified(S54, ch, head, read=lambda f: "{}")
    assert not r["verified"]
    left = {x["target"] for x in r["left"]}
    assert left == {"dbcontext", "migrations"}
    assert {x["target"] for x in r["gone"]} == {"connection_string"}
    v = sb.delete_violation(r)
    assert v and "FunnelsDbContext.cs" in v[0]["en"] and "مش حذف" in v[0]["ar"]


def test_delete_verified_when_gone():
    ch = [{"filename": "src/Api/Data/FunnelsDbContext.cs", "status": "removed", "patch": ""},
          {"filename": "src/Api/Migrations/2026_Init.cs", "status": "removed", "patch": ""},
          {"filename": "src/Api/appsettings.json", "status": "modified",
           "patch": "-  \"ConnectionStrings\": {}\n"}]
    r = sb.delete_verified(S54, ch, ["src/Api/Program.cs", "src/Api/appsettings.json"],
                           read=lambda f: "{}")
    assert r["verified"] and sb.delete_violation(r) == []
    assert sb.kinds_of(S54["title"], S54["brief"], FB)[0] == "delete"
    assert sb.missing_deliverable(S54, sb.bounds_for(S54), []) == []


def test_check_step_runs_delete_verification(events, monkeypatch):
    from initiatives import constraints
    monkeypatch.setattr(constraints, "_repo_of_pr", lambda t, u, d: FB)
    ch = {S54["pr_urls"][0]: [{"filename": "src/Api/Program.cs", "status": "modified",
                               "patch": "-x\n"}]}
    res = sb.check_step("t", S54, [S54], fetch=ch.get,
                        head=lambda u: ["src/Api/Data/FunnelsDbContext.cs"])
    assert res["checked"] and [v["check"] for v in res["violations"]] == ["delete"]
