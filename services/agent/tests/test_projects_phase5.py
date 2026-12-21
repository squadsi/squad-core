"""Projects Phase 5 — new builds end to end (initiatives/greenfield.py and
the pieces it touches): customer-created empty repo card + poll / webhook /
check-again, empty-repo detection, foundation milestone, context-repo clash
check, kickoff risk dedupe + path grounding, /project help + repo command."""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from initiatives import greenfield as gf
from initiatives import kickoff_context as kc
from initiatives import kickoff_state as ks
from initiatives import plan as pl


def _run(coro):
    return asyncio.run(coro)


# ── pure helpers ─────────────────────────────────────────────────────────

def test_slugify():
    assert gf.slugify("Notes Export (v2)!") == "notes-export-v2"
    assert gf.slugify("  --Hello__World--  ") == "hello-world"
    assert gf.slugify("مشروع الدفع", "project-abc123") == "project-abc123"
    assert len(gf.slugify("x" * 200)) <= 60


def test_new_repo_url_org_user_none():
    assert gf.new_repo_url("acme-org", "Organization", "notes-app") == (
        "https://github.com/organizations/acme-org/repositories/new?name=notes-app"
        "&visibility=private")
    assert gf.new_repo_url("alex", "User", "a b") == (
        "https://github.com/new?name=a%20b&visibility=private&owner=alex")
    assert gf.new_repo_url("", "", "x") == "https://github.com/new?name=x&visibility=private"


def test_settings_url():
    assert gf.settings_url("acme-org", "Organization", 138078595) == (
        "https://github.com/organizations/acme-org/settings/installations/138078595")
    assert gf.settings_url("alex", "User", 5) == "https://github.com/settings/installations/5"
    assert gf.settings_url("x", "Organization", None) == ""


def test_classify_root():
    assert gf.classify_root([]) == "empty"
    assert gf.classify_root(["README.md", "LICENSE", ".gitignore"]) == "empty"
    assert gf.classify_root(["README.md", "src"]) == "code"
    assert gf.classify_root(["package.json"]) == "code"


def _iso(dt):
    return dt.isoformat()


def test_match_new_by_name_single_and_several():
    since = datetime(2026, 10, 26, 8, 0, tzinfo=timezone.utc)
    old = _iso(since - timedelta(days=30)).replace("+00:00", "Z")
    new = _iso(since + timedelta(minutes=3)).replace("+00:00", "Z")
    repos = [{"full_name": "Org/legacy", "name": "legacy", "created_at": old},
             {"full_name": "Org/notes-app", "name": "notes-app", "created_at": old},
             {"full_name": "Org/fresh", "name": "fresh", "created_at": new}]
    assert gf.match_new(repos, slug="notes-app", since=_iso(since), connected=set()) == {
        "repo": "Org/notes-app", "by": "name", "several": []}
    m = gf.match_new(repos, slug="other", since=_iso(since), connected=set())
    assert m["repo"] == "Org/fresh" and m["by"] == "new"
    # already connected repos never count as "the new one"
    m = gf.match_new(repos, slug="other", since=_iso(since), connected={"org/fresh"})
    assert m["repo"] == ""
    repos.append({"full_name": "Org/fresh2", "name": "fresh2", "created_at": new})
    m = gf.match_new(repos, slug="other", since=_iso(since), connected=set())
    assert m["repo"] == "" and set(m["several"]) == {"Org/fresh", "Org/fresh2"}


def test_pick_for_only_takes_other_names_when_single_waiting():
    since = datetime(2026, 10, 26, 8, 0, tzinfo=timezone.utc)
    st = {"slug": "notes-app", "since": _iso(since)}
    newer = _iso(since + timedelta(minutes=1))
    assert gf.pick_for([{"full_name": "Org/notes-app", "name": "notes-app"}], st,
                       connected=set(), only_one_waiting=False) == "Org/notes-app"
    other = [{"full_name": "Org/x", "name": "x", "created_at": newer}]
    assert gf.pick_for(other, st, connected=set(), only_one_waiting=False) == ""
    assert gf.pick_for(other, st, connected=set(), only_one_waiting=True) == "Org/x"
    # webhook rows without created_at: the suggested name only
    assert gf.pick_for([{"full_name": "Org/x", "name": "x"}], st, connected=set(),
                       only_one_waiting=True) == ""


def test_next_delay_and_expired():
    assert gf.next_delay(0) == gf.FAST_S
    assert gf.next_delay(gf.FAST_POLLS) == gf.SLOW_S
    now = datetime.now(timezone.utc)
    assert gf.expired({"since": _iso(now - timedelta(hours=gf.WAIT_MAX_H + 1))})
    assert not gf.expired({"since": _iso(now - timedelta(hours=1))})
    assert not gf.expired({"since": "garbage"})


def test_name_terms_and_find_clashes():
    terms = gf.name_terms({"name": "Funnels builder"},
                          {"scope_in": ["Funnel steps editor", "Magic Block pages"]})
    assert "funnel" in terms and "builder" in terms and "step" in terms
    assert "page" not in terms   # generic words never count
    nodes = [{"kind": "endpoint", "name": "POST ai/funnel/compose-step", "repo": "AI Project"},
             {"kind": "db_table", "name": "funnels", "repo": "Main App"},
             {"kind": "route", "name": "/settings", "repo": "Main App"},
             {"kind": "component", "name": "FunnelStepCard", "repo": "Main App"}]
    found = gf.find_clashes(terms, nodes)
    names = {c["name"] for c in found}
    assert "funnels" in names and "POST ai/funnel/compose-step" in names
    assert "FunnelStepCard" in names
    assert "/settings" not in names
    assert gf.find_clashes([], nodes) == []


def test_stack_hint():
    assert gf.stack_hint({}, {"slots": {"stack": "FastAPI + Postgres"}}) == "FastAPI + Postgres"
    assert gf.stack_hint({"constraints": ["Stack: Angular 17 standalone"]}, {}) == \
        "Angular 17 standalone"
    assert gf.stack_hint({"decisions": [{"text": "Tech stack: Next.js"}]}, {}) == "Next.js"
    assert gf.stack_hint({"constraints": ["Must not break Main App"]}, {}) == ""


# ── plan: foundation milestone ───────────────────────────────────────────

def _plan(specs):
    return pl.normalize_plan({"features": [{"title": "F", "milestones": [
        {"title": "Foundation", "outcome": "the empty project runs", "acceptance": ["runs"],
         "specs": specs},
        {"title": "M2", "outcome": "x", "acceptance": ["y"], "spec_estimate": 6}]}]})


def test_foundation_problems():
    good = _plan([{"title": "Project structure and README", "brief": "FastAPI skeleton"},
                  {"title": "Lint and test setup", "brief": "ruff + pytest, one passing test"},
                  {"title": "CI workflow", "brief": ".github/workflows/ci.yml runs lint+tests"}])
    assert pl.foundation_problems(good) == []
    bad = _plan([{"title": "Notes model", "brief": "a"}, {"title": "Notes API", "brief": "b"},
                 {"title": "Notes UI", "brief": "c"}])
    errs = pl.foundation_problems(bad)
    assert errs and "README" in errs[0] and "CI workflow" in errs[0] and "tests" in errs[0]


def test_gates_validate_adds_foundation_only_for_new_builds():
    from initiatives import gates
    bad = _plan([{"title": "Notes model", "brief": "a"}, {"title": "Notes API", "brief": "b"},
                 {"title": "Notes UI", "brief": "c"}])
    assert gates._validate(bad, {"block": ""})["ok"] is True
    v = gates._validate(bad, {"block": pl.FOUNDATION_RULES})
    assert v["ok"] is False and any("foundation" in e for e in v["errors"])


def test_plan_prompt_carries_the_greenfield_block():
    p = pl.plan_prompt(initiative={"name": "N", "kind": "new"}, charter={"goal": "g"},
                       decisions_block="", code_block="", repos=["notes-app"],
                       extra="NEW BUILD block")
    assert "NEW BUILD block" in p
    assert "NEW BUILD block" not in pl.plan_prompt(
        initiative={"name": "N"}, charter={}, decisions_block="", code_block="", repos=[])


def test_plan_block_without_context(monkeypatch):
    monkeypatch.setattr(gf, "clashes", lambda *a, **k: [
        {"term": "funnel", "kind": "db_table", "name": "funnels", "repo": "Main App"}])
    monkeypatch.setattr(gf, "design_facts", lambda *a, **k: [
        "Main App: design-system / theme files: src/styles/tokens.scss."])
    from initiatives import test_guard
    monkeypatch.setattr(test_guard, "requested", lambda t, i: True)   # asked for tests
    out = gf.plan_block("t", {"id": "ini_1", "name": "Funnels", "charter_json": {}},
                        {"constraints": ["Stack: Angular"]})
    assert pl.FOUNDATION_RULES in out["block"]
    monkeypatch.setattr(test_guard, "requested", lambda t, i: False)  # 2026-11-03: not asked
    assert "NO test setup" in gf.plan_block("t", {"id": "ini_1", "name": "Funnels", "charter_json": {}},
                                            {"constraints": ["Stack: Angular"]})["block"]
    assert "Stack: Angular" in out["block"] and "funnels" in out["block"]
    assert "tokens.scss" in out["block"]
    assert out["stack"] == "Angular" and len(out["clashes"]) == 1
    assert "funnels" in gf.clash_text(out["clashes"], "en")
    assert gf.clash_text([], "en") == ""


# ── kickoff: near-duplicate risks + made-up paths (Phase-4 dry run) ──────

def test_similar_risk_catches_rewording():
    a = "Design drift: nobody owns keeping the copied design system in sync with Main App."
    b = ("The design system copied from Main App may drift over time with no owner to keep "
         "it aligned.")
    assert ks.similar_risk(a, b)
    c = "Payments: refunds, failed webhooks and double charges need careful tests."
    d = "Login changes can lock users out — we need a safe way back."
    assert not ks.similar_risk(c, d)
    assert ks.dedupe_risks([a, b, c]) == [a, c]


def test_add_risk_uses_the_stronger_dedupe():
    st = ks.new_state(kind="new", lang="en")
    assert ks.add_risk(st, "The copied design system drifts from Main App and nobody owns it.")
    assert not ks.add_risk(st, "Nobody owns the copied design system, so it drifts from Main "
                               "App over time.")
    assert len(st["risks"]) == 1


def test_cited_and_unknown_paths():
    assert kc.cited_paths("put it in shared/ui like Main App") == ["shared/ui"]
    assert kc.cited_paths("use src/app/funnels/funnel.service.ts") == [
        "src/app/funnels/funnel.service.ts"]
    assert kc.cited_paths("Slack/WhatsApp and/or email, see https://x.io/a/b/c") == []
    st = {"facts": {"p1": {"lines": ["Main App: design-system / theme files: "
                                     "src/styles/design-system/_tokens.scss."]}},
          "turns": [{"role": "user", "text": "keep it under libs/funnels please"}]}
    assert kc.unknown_paths("reuse src/styles/design-system/_tokens.scss", st) == []
    assert kc.unknown_paths("the user said libs/funnels", st) == []
    assert kc.unknown_paths("copy shared/ui components", st) == ["shared/ui"]
    assert kc.ungrounded("Proposal: copy shared/ui components from Main App", st)


def test_scrub_proposals_keeps_the_question_drops_the_made_up_path():
    st = {"facts": {}, "turns": [],
          "open_questions": [{"text": "Which design parts first?",
                              "proposal": "Copy shared/ui from Main App"},
                             {"text": "Which funnel type first?", "proposal": "Lead magnet"}],
          "alternatives": ["Start in apps/funnels/src", "Start with one funnel type"]}
    assert kc.scrub_proposals(st) == 2
    assert st["open_questions"][0] == {"text": "Which design parts first?", "proposal": ""}
    assert st["open_questions"][1]["proposal"] == "Lead magnet"
    assert st["alternatives"] == ["Start with one funnel type"]


def test_stack_slot_new_only_and_in_the_sheet():
    assert "stack" in [s[0] for s in ks.slot_bank("new")]
    assert "existing" not in [s[0] for s in ks.slot_bank("new")]
    assert "stack" not in [s[0] for s in ks.slot_bank("continuation")]
    st = ks.new_state(kind="new", lang="en")
    st["slots"] = {"goal": "notes app", "scope_in": ["notes"], "scope_out": ["sync"],
                   "stack": "FastAPI + SQLite"}
    ch = ks.charter_from(st)
    assert "Stack: FastAPI + SQLite" in ch.get("constraints", [])
    st["slots"]["stack"] = "you choose"
    assert "constraints" not in ks.charter_from(st) or not any(
        c.startswith("Stack:") for c in ks.charter_from(st)["constraints"])


def test_kickoff_prompt_mentions_new_build_stack():
    from initiatives import kickoff
    st = ks.new_state(kind="new", lang="en")
    assert "NEW BUILD" in kickoff.llm_message(st, "hi")
    st2 = ks.new_state(kind="continuation", lang="en")
    assert "NEW BUILD" not in kickoff.llm_message(st2, "hi")


def test_approved_text_waiting_repo():
    from initiatives import kickoff
    t = kickoff.approved_text({"name": "Notes"}, {"next_status": "planning",
                                                  "waiting_repo": True, "items": []}, "en")
    assert "empty one on GitHub" in t
    t2 = kickoff.approved_text({"name": "Notes"}, {"next_status": "planning", "items": []}, "en")
    assert "planning the first goal" in t2


# ── /project help + repo sub-command ─────────────────────────────────────

@pytest.mark.parametrize("usage", ["USAGE_EN", "USAGE_AR"])
def test_help_lists_phase4_and_5_commands(usage):
    from commands.handlers import project as P
    text = getattr(P, usage)
    for verb in ("/project timeline", "/project handoff", "/project redraft", "/project kind",
                 "/project repo"):
        assert verb in text, verb
    assert "<owner|lead|contributor|viewer|A>" in text
    assert "<email> <owner" not in text and "<الإيميل> <owner" not in text


def test_parse_repo_sub_and_aliases():
    from commands.handlers import project as P
    assert P.parse("repo Notes Org/app") == ("repo", "Notes Org/app")
    assert P.parse("ريبو Notes") == ("repo", "Notes")
    assert "repo" in P._REF_TEXT and "repo" in P._HANDLERS


def test_project_repo_parse_arg():
    from commands.handlers import project_repo as R
    assert R.parse_arg("") == ("card", "")
    assert R.parse_arg("check") == ("check", "")
    assert R.parse_arg("acme-org/notes-app") == ("connect", "acme-org/notes-app")
    assert R.parse_arg("https://github.com/acme-org/notes-app.git") == (
        "connect", "acme-org/notes-app")
    assert R.parse_arg("hello there")[0] == "bad"


def test_ui_knows_the_repo_card():
    from chat import ui
    assert "repo_create" in ui.UI_KINDS
    assert "owner/name" in ui._prompt("other", "repo_create", "en")


def test_detect_kind_tiny_trivial_repo_is_new(monkeypatch):
    from chat import ui
    monkeypatch.setattr(ui, "_repo_size", lambda full: 2)

    async def trivial(full):
        return True

    monkeypatch.setattr(ui, "_trivial_only", trivial)
    assert _run(ui.detect_kind([{"github": ["Org/readme-only"]}])) == "new"

    async def code(full):
        return False

    monkeypatch.setattr(ui, "_trivial_only", code)
    assert _run(ui.detect_kind([{"github": ["Org/tiny-code"]}])) == "continuation"


# ── connect / poll job (stores faked) ────────────────────────────────────

def test_connect_refuses_repos_outside_the_tenants_installations(monkeypatch):
    monkeypatch.setattr(gf, "installations", lambda t: [
        {"installation_id": 1, "owner": "acme-org", "owner_l": "acme-org",
         "type": "Organization"}])
    res = _run(gf.connect("t", {"id": "ini_1"}, "SomeoneElse/repo", by="u", source="typed"))
    assert res["ok"] is False and res["error"] == "not_installed"
    assert "isn't installed" in gf.connected_text({"name": "N"}, res, "en")
    assert not gf.owner_allowed("t", "noslash")


class _FakeStore:
    def __init__(self, ini):
        self.ini = ini
        self.saved = []
        self.repos = []

    def get(self, t, iid):
        return self.ini

    def initiative_repos(self, t, iid, role="target"):
        return self.repos

    def save_charter_key(self, t, iid, key, value):
        self.saved.append(value)
        self.ini.setdefault("charter_json", {})[key] = dict(value)

    def resolve_cell(self, *a, **k):
        return {"A": "u1"}

    def get_user(self, uid, t):
        return {"id": uid, "role": "owner", "tenant_id": t} if uid else None


def _poll_env(monkeypatch, *, found=None):
    since = datetime.now(timezone.utc).isoformat()
    ini = {"id": "ini_1", "name": "Notes", "status": "planning", "kind": "new",
           "charter_json": {"greenfield": {"status": "waiting", "slug": "notes", "since": since,
                                           "polls": 0, "card_sent": False, "gen": 1}}}
    fs = _FakeStore(ini)
    from initiatives import notify, store
    for name in ("get", "initiative_repos", "save_charter_key", "resolve_cell", "get_user"):
        monkeypatch.setattr(store, name, getattr(fs, name))
    monkeypatch.setattr(gf, "enabled", lambda *a, **k: True)
    calls = {"cards": 0, "polls": [], "sent": [], "connect": []}

    async def deliver(t, i, u, lang):
        calls["cards"] += 1
        return {"sent": True, "channel": "slack"}

    async def check(t, i, *, by, source):
        if found:
            calls["connect"].append(found)
            return {"found": True, "result": {"ok": True, "repo": found, "status": "planning",
                                              "plan_job": "aj_1", "facts": {}}}
        return {"found": False, "several": [], "no_install": False}

    async def send(*a, **k):
        calls["sent"].append(a[2])
        return {"sent": True}

    monkeypatch.setattr(gf, "deliver_card", deliver)
    monkeypatch.setattr(gf, "check", check)
    monkeypatch.setattr(gf, "schedule_poll",
                        lambda t, i, st, *, delay_s: calls["polls"].append(delay_s))
    monkeypatch.setattr(notify, "send", send)
    return fs, calls


def test_poll_job_sends_the_card_once_then_keeps_looking(monkeypatch):
    fs, calls = _poll_env(monkeypatch)
    job = {"id": "aj", "payload": {"tenant_id": "t", "initiative_id": "ini_1"}}
    _run(gf.run(job, object()))
    _run(gf.run(job, object()))
    assert calls["cards"] == 1
    assert calls["polls"] == [gf.FAST_S, gf.FAST_S]
    assert fs.ini["charter_json"]["greenfield"]["polls"] == 2


def test_poll_job_connects_and_tells_the_a(monkeypatch):
    fs, calls = _poll_env(monkeypatch, found="acme-org/notes")
    _run(gf.run({"id": "aj", "payload": {"tenant_id": "t", "initiative_id": "ini_1"}}, object()))
    assert calls["connect"] == ["acme-org/notes"]
    assert calls["polls"] == []
    assert calls["sent"] and "acme-org/notes" in calls["sent"][0]
    assert "foundation" in calls["sent"][0]


def test_poll_job_expires(monkeypatch):
    fs, calls = _poll_env(monkeypatch)
    fs.ini["charter_json"]["greenfield"]["since"] = (
        datetime.now(timezone.utc) - timedelta(hours=gf.WAIT_MAX_H + 2)).isoformat()
    _run(gf.run({"id": "aj", "payload": {"tenant_id": "t", "initiative_id": "ini_1"}}, object()))
    assert fs.ini["charter_json"]["greenfield"]["status"] == "expired"
    assert calls["polls"] == [] and calls["sent"]


def test_poll_job_stops_when_a_repo_was_linked_meanwhile(monkeypatch):
    fs, calls = _poll_env(monkeypatch)
    fs.repos = [{"project_id": "proj_x", "repo_name": "x"}]
    from initiatives import gates
    planned = []
    monkeypatch.setattr(gates, "schedule_plan", lambda *a, **k: planned.append(k.get("key")))
    _run(gf.run({"id": "aj", "payload": {"tenant_id": "t", "initiative_id": "ini_1"}}, object()))
    assert fs.ini["charter_json"]["greenfield"]["status"] == "connected"
    assert planned == ["repo:linked"] and calls["cards"] == 0


def test_poll_job_flag_off_is_a_noop(monkeypatch):
    monkeypatch.setattr(gf, "enabled", lambda *a, **k: False)
    assert _run(gf.run({"id": "aj", "payload": {"tenant_id": "t", "initiative_id": "i"}},
                       object())) is None


def test_start_wait_is_idempotent(monkeypatch):
    ini = {"id": "ini_abcdef", "name": "Notes Export", "charter_json": {}}
    fs = _FakeStore(ini)
    from initiatives import store
    monkeypatch.setattr(store, "save_charter_key", fs.save_charter_key)
    polls = []
    monkeypatch.setattr(gf, "schedule_poll", lambda t, i, st, *, delay_s: polls.append(st["gen"]))
    st = gf.start_wait("t", ini, user_id="u1", lang="en")
    assert st["status"] == "waiting" and st["slug"] == "notes-export" and polls == [1]
    gf.start_wait("t", ini, user_id="u1", lang="en")
    assert polls == [1]      # already waiting: no second poll chain


def test_empty_guard_needs_known_empty_targets(monkeypatch):
    monkeypatch.setattr(gf, "enabled", lambda *a, **k: True)

    async def unknown(t, i):
        return None

    monkeypatch.setattr(gf, "targets_empty", unknown)
    assert _run(gf.empty_guard("t", "ini_1")) is False


def test_card_body_mentions_links_and_readme(monkeypatch):
    monkeypatch.setattr(gf, "installations", lambda t: [
        {"installation_id": 138078595, "owner": "acme-org", "owner_l": "acme-org",
         "type": "Organization"}])

    async def info_all(inst):
        return {**inst, "selection": "all", "settings_url": "https://x/settings"}

    monkeypatch.setattr(gf, "installation_info", info_all)
    body = _run(gf.card_body("t", {"id": "ini_1", "name": "Notes"}, {"slug": "notes"}, "en"))
    assert "repositories/new?name=notes&visibility=private" in body
    assert "Add a README file" in body and "already sees every repo" in body
    assert "/project repo ini_1 owner/name" in body

    async def info_sel(inst):
        return {**inst, "selection": "selected", "settings_url": "https://x/settings"}

    monkeypatch.setattr(gf, "installation_info", info_sel)
    body = _run(gf.card_body("t", {"id": "ini_1", "name": "Notes"}, {"slug": "notes"}, "ar"))
    assert "https://x/settings" in body
    monkeypatch.setattr(gf, "installations", lambda t: [])
    body = _run(gf.card_body("t", {"id": "ini_1", "name": "Notes"}, {"slug": "notes"}, "en"))
    assert "/integrations" in body


def test_card_buttons():
    keys = [b.key for b in gf.card_buttons()]
    assert keys == ["check", "other"]
    assert gf.card_buttons()[1].needs_text


def test_webhook_schedules_greenfield(monkeypatch):
    from api import github_app
    seen = []

    async def fake(inst, rows):
        seen.append((inst, rows))
        return 1

    monkeypatch.setattr(gf, "on_repos_added", fake)

    async def go():
        github_app._schedule_greenfield(42, [{"full_name": "Org/a", "name": "a"}, {"x": 1}])
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    _run(go())
    assert seen == [(42, [{"full_name": "Org/a", "name": "a", "created_at": ""}])]


def test_durable_handler_registered():
    from job_queue import durable_handlers  # noqa: F401
    from job_queue.durable_runner import _HANDLERS
    assert gf.JOB_WAIT in _HANDLERS
