"""Squad fix #7 (Alex plan, 2026-11-16): merge + deploy order for >1 PR, stacked PRs
retargeted / explained, legacy «ready» notices through pr_ready_gate. No DB, no network."""
from __future__ import annotations

import asyncio
import json
import pathlib
import sys
from unittest.mock import MagicMock

import pytest

from approval import legacy_ready as lr
from v2 import merged_final_state as mfs
from v2 import request_status as rs
from v2.orchestration import merge_plan as mp
from v2.orchestration import stacked_prs as stk

pytestmark = pytest.mark.unit

ROOT = pathlib.Path(__file__).resolve().parents[1]
V1 = "https://github.com/Acme/acmev1/pull/123"
APP = "https://github.com/Acme/acmeapp/pull/108"
P134 = "https://github.com/Acme/acmev1/pull/134"
P135 = "https://github.com/Acme/acmev1/pull/135"


@pytest.fixture(autouse=True)
def _flags(monkeypatch):
    for k in ("LOCAL_SHADOW_MODE",):
        monkeypatch.delenv(k, raising=False)
    import flags.service as fs
    monkeypatch.setattr(fs, "get", lambda name, tenant_id=None, default=None: default)


@pytest.fixture(autouse=True)
def _sq_output_root2_legacy_merge_order(monkeypatch):
    pass


def _v1(**kw):
    return {"url": V1, "repo": "Acme/acmev1", "head": "squadcode/a", "base": "newversion",
            "service": "Acme V1", "files": ["ACA.Data/Migrations/20261111_Templates.cs",
                                                 "ACA.API/Controllers/FunnelController.cs"], **kw}


def _app(**kw):
    return {"url": APP, "repo": "Acme/acmeapp", "head": "squadcode/b", "base": "review",
            "service": "Main App", "files": ["src/app/funnels/create/create.component.ts",
                                             "src/app/funnels/create/create.component.html"], **kw}


def test_server_before_client_fallback_without_migration():
    plan = mp.build([_app(), _v1(files=["ACA.API/Controllers/FunnelController.cs"])])
    assert plan["edges"][0]["kind"] == mp.SIDE and plan["steps"][0]["url"] == V1


def test_plan_dependencies_order_same_repo_without_deploy():
    a = {"url": P134, "repo": "Acme/acmev1", "head": "h1", "base": "newversion", "todo_ids": ["t1"]}
    b = {"url": P135, "repo": "Acme/acmev1", "head": "h2", "base": "newversion", "todo_ids": ["t2"]}
    plan = mp.build([b, a], todo_deps={"t2": ["t1"]})
    assert [s["url"] for s in plan["steps"]] == [P134, P135] and plan["edges"][0]["kind"] == mp.PLAN
    assert not any(s["kind"] == "deploy" for s in plan["steps"])


def test_stacked_child_after_parent_into_real_base_and_explained():
    parent = {"url": P134, "repo": "Acme/acmev1", "head": "fix/funnel-templates-e2e", "base": "newversion"}
    child = {"url": P135, "repo": "Acme/acmev1", "head": "fix/funnel-editor", "base": "fix/funnel-templates-e2e"}
    plan = mp.build([child, parent])
    assert [s["url"] for s in plan["steps"]] == [P134, P135]
    assert plan["steps"][1]["base"] == "newversion"
    txt = "\n".join(mp.lines(plan))
    assert "acmev1#135 is stacked on acmev1#134: merge acmev1#134 first" in txt
    assert "moves acmev1#135 onto newversion by itself" in txt
    assert "Do not merge acmev1#135 into acmev1#134's branch" in txt


def test_independent_prs_any_order_and_single_pr_silent():
    a = {"url": P134, "repo": "Acme/acmev1", "files": ["README.md"]}
    b = {"url": APP, "repo": "Acme/acmeapp", "files": ["docs/x.md"]}
    assert mp.lines(mp.build([a, b])) == ["These pull requests do not depend on each other, so merge them in "
                                          "any order: acmev1#134, acmeapp#108."]
    assert mp.lines(mp.build([a])) == [] and mp.card_block(mp.build([a])) == ""


def test_cycle_is_stated():
    a = {"url": P134, "repo": "r/x", "todo_ids": ["t1"]}
    b = {"url": P135, "repo": "r/x", "todo_ids": ["t2"]}
    plan = mp.build([a, b], todo_deps={"t1": ["t2"], "t2": ["t1"]})
    assert len([s for s in plan["steps"] if s["kind"] == "merge"]) == 2


def test_card_block_english_and_arabic_slots(monkeypatch):
    plan = mp.build([_app(), _v1()])
    en = mp.card_block(plan)
    assert en.startswith("*🔀 Merge and deploy order*") and "1. Merge acmev1#123" in en
    held = mp.card_block(plan, held=True)
    assert "(once the problems above are fixed)" in held.split("\n")[0]
    from v2 import card_sentences as cs
    ar = mp.card_block(plan, lang="ar")
    if cs.enabled():
        assert cs.SLOT_START in ar


def test_migration_and_side_detection():
    assert mp.is_migration("ACA.Data/Migrations/20261111_X.cs") and mp.is_migration("alembic/versions/1_a.py")
    assert mp.is_migration("db/seed.sql") and not mp.is_migration("src/app/migrate-button.ts")
    assert mp.side(["a/Controllers/X.cs"]) == "server" and mp.side(["src/app/a.component.ts"]) == "client"
    assert mp.side(["a/Controllers/X.cs", "src/app/a.component.html"]) == ""


def test_todo_deps_from_titles():
    todos = [{"id": "t1", "data": {"title": "Add endpoint"}},
             {"id": "t2", "data": {"title": "Use endpoint", "depends_on_todos": ["Add endpoint", "nope"]}}]
    assert mp.todo_deps_of("spec_x", list_todos=lambda s: todos) == {"t2": ["t1"]}


# ── merge_plan.finalize ─────────────────────────────────────────────────
class _Http:
    def __init__(self):
        self.patches = []

    def patch(self, url, headers=None, json=None, timeout=None):
        self.patches.append((url, json))
        return MagicMock(status_code=200)


def _facts(url):
    return {**(_v1() if url == V1 else _app()), "url": url, "number": int(url.rsplit("/", 1)[1]),
            "body": "> header\nbody", "state": "open", "merged": False}


def _ms():
    return [{"pr_url": V1, "project_id": "p_v1", "project_name": "Acme V1", "todo_id": "t1"},
            {"pr_url": APP, "project_id": "p_app", "project_name": "Main App", "todo_id": "t2"}]


def test_finalize_writes_every_body_and_returns_card(monkeypatch):
    from v2.contracts import merge_order as mo
    called = []

    async def _mof(*a, **k):
        called.append(1)
        return "*🔀 Merge order*\n• legacy"
    monkeypatch.setattr(mo, "finalize", _mof)
    monkeypatch.setattr(mp, "_hdr", lambda repo: {"Authorization": "token x"})
    monkeypatch.setattr(mp, "todo_deps_of", lambda sid: {})
    http = _Http()
    out = asyncio.run(mp.finalize({"id": "s", "tenant_id": "t"}, {}, _ms(), None, gate=None, spec_id="sp",
                                  facts=_facts, http=http))
    assert called and out.startswith("*🔀 Merge and deploy order*") and "legacy" not in out
    assert len(http.patches) == 2 and all(mp.SECTION_START in p[1]["body"] for p in http.patches)


def test_finalize_dont_merge_card_skips_contract_offer_but_states_order(monkeypatch):
    from v2.contracts import merge_order as mo
    from v2.orchestration import result_card as rc

    async def _boom(*a, **k):
        raise AssertionError("no merge offer while «don't merge»")
    monkeypatch.setattr(mo, "finalize", _boom)
    monkeypatch.setattr(rc, "no_merge_offer", lambda g: True)
    monkeypatch.setattr(mp, "_hdr", lambda repo: {"Authorization": "token x"})
    monkeypatch.setattr(mp, "todo_deps_of", lambda sid: {})
    out = asyncio.run(mp.finalize({}, {}, _ms(), None, gate={"status": "blocked"}, facts=_facts, http=_Http()))
    assert "(once the problems above are fixed)" in out


def test_finalize_single_pr_returns_legacy_without_github(monkeypatch):
    from v2.contracts import merge_order as mo

    async def _mof(*a, **k):
        return ""
    monkeypatch.setattr(mo, "finalize", _mof)
    out = asyncio.run(mp.finalize({}, {}, _ms()[:1], None, facts=lambda u: 1 / 0))
    assert out == ""


# ── stacked_prs ─────────────────────────────────────────────────────────
class _GH:
    """Fake GitHub: open PRs by (base|head) query, PATCH + comment recorder."""

    def __init__(self, open_prs):
        self.open = open_prs
        self.patches, self.comments = [], []

    def get(self, url, headers=None, params=None, timeout=None):
        p = params or {}
        res = [x for x in self.open
               if ("base" not in p or x["base"]["ref"] == p["base"])
               and ("head" not in p or x["head"]["ref"] == p["head"].split(":", 1)[1])]
        return MagicMock(status_code=200, json=lambda: res)

    def patch(self, url, headers=None, json=None, timeout=None):
        self.patches.append((url, json))
        return MagicMock(status_code=200, json=lambda: {})

    def post(self, url, headers=None, json=None, timeout=None):
        self.comments.append((url, json["body"]))
        return MagicMock(status_code=201)


def _pr(num, head, base, repo="Acme/acmev1"):
    return {"number": num, "html_url": f"https://github.com/{repo}/pull/{num}", "state": "open",
            "head": {"ref": head}, "base": {"ref": base}}


def _merged(num, head, base, default="newversion", repo="Acme/acmev1"):
    return {"action": "closed", "repository": {"full_name": repo, "default_branch": default},
            "pull_request": {**_pr(num, head, base, repo), "merged": True, "state": "closed",
                             "merged_by": {"login": "acme-owner"}, "id": num}}


@pytest.fixture
def gh_hdr(monkeypatch):
    monkeypatch.setattr(stk, "_hdr", lambda repo: {"Authorization": "token x"})


def test_parent_merged_child_retargeted_to_real_base(gh_hdr):
    gh = _GH([_pr(135, "fix/editor", "fix/templates")])
    out = stk.retarget_children(_merged(134, "fix/templates", "newversion"), http=gh, is_squad=lambda c: True)
    assert out == [{"child_url": P135, "child_number": 135, "from": "fix/templates", "to": "newversion",
                    "parent_url": P134}]
    assert gh.patches == [("https://api.github.com/repos/Acme/acmev1/pulls/135", {"base": "newversion"})]
    assert "now targets newversion" in gh.comments[0][1]


def test_human_child_pr_is_never_retargeted(gh_hdr):
    gh = _GH([_pr(140, "someone/branch", "fix/templates")])
    assert stk.retarget_children(_merged(134, "fix/templates", "newversion"), http=gh,
                                 is_squad=lambda c: False) == []
    assert gh.patches == []


def test_parent_merged_into_dead_feature_branch_goes_to_default(gh_hdr, monkeypatch):
    import workspace.branch_resolver as br
    monkeypatch.setattr(br, "github_default_branch", lambda repo, token=None, http=None: "newversion")
    gh = _GH([_pr(135, "fix/editor", "fix/templates")])
    out = stk.retarget_children(_merged(134, "fix/templates", "fix/old-feature"), http=gh, is_squad=lambda c: True)
    assert out[0]["to"] == "newversion"


def test_child_merged_into_open_parent_detected_and_parent_commented(gh_hdr):
    gh = _GH([_pr(134, "fix/templates", "newversion")])
    par = stk.open_parent(_merged(135, "fix/editor", "fix/templates"), http=gh)
    assert par == {"url": P134, "number": 134, "real": "newversion"}
    assert "now also contains the changes of acmev1#135" in gh.comments[0][1]
    assert stk.open_parent(_merged(134, "fix/templates", "newversion"), http=gh) is None


def test_is_squad_pr_by_branch_or_session():
    assert stk.is_squad_pr({"head": {"ref": "squadcode/x"}})
    assert stk.is_squad_pr({"head": {"ref": "feat"}, "html_url": P135}, sessions=lambda u, b: ["s1"])
    assert not stk.is_squad_pr({"head": {"ref": "feat"}, "html_url": P135}, sessions=lambda u, b: [])


# ── merged_final_state: «merged into #parent» is not «done» ───────────
class _Store:
    def __init__(self, sessions, ms):
        self.sessions, self.ms = sessions, ms

    def fetch_all(self, sql, params=None):
        q = " ".join(sql.split())
        if q.startswith("SELECT DISTINCT session_id FROM milestones WHERE lower"):
            return [{"session_id": m["session_id"]} for m in self.ms if mfs.norm_url(m["pr_url"]) == params[0]]
        if q.startswith("SELECT DISTINCT pr_url FROM milestones WHERE session_id"):
            return [{"pr_url": m["pr_url"]} for m in self.ms if m["session_id"] == params[0]]
        if q.startswith("SELECT id FROM v2_sessions WHERE updated_at"):
            needle = params[0].strip("%").lower()
            return [{"id": sid} for sid, s in self.sessions.items()
                    if needle in json.dumps((s.get("data") or {}).get("merge_final") or {}).lower()]
        return []

    def fetch_one(self, sql, params=None):
        return self.sessions.get(params[0])

    def get_cursor(self):
        store = self

        class _C:
            row = None

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, params=None):
                q = " ".join(sql.split())
                if q.startswith("SELECT * FROM v2_sessions"):
                    r = store.sessions.get(params[0])
                    self.row = json.loads(json.dumps(r)) if r else None
                elif "'{merge_final}'" in q:
                    store.sessions[params[1]].setdefault("data", {})["merge_final"] = json.loads(params[0])
                elif q.startswith("UPDATE v2_sessions SET state"):
                    store.sessions[params[0]]["state"] = "completed"

            def fetchone(self):
                return self.row

        return _C()


def _sess(sid, lang="en"):
    return {"id": sid, "phone": "U1", "channel": "slack", "chat_id": "C1", "tenant_id": "t1", "state": "completed",
            "pr_url": "", "data": {"anchor": {"channel": "slack", "chat_id": "C1", "msg_id": "1.1", "root": "1.1",
                                              "status": "done", "lang": lang}}}


@pytest.fixture
def mf_env(monkeypatch):
    sent, reacts = [], []

    def setup(sessions, ms, gh):
        store = _Store(sessions, ms)
        fake = MagicMock()
        fake.fetch_all, fake.fetch_one, fake.get_cursor = store.fetch_all, store.fetch_one, store.get_cursor
        monkeypatch.setitem(sys.modules, "db", fake)
        import httpx

        import shared
        from v2 import audience

        async def _raw(phone, text, channel="whatsapp", chat_id=None, *, reply_to=None, session=None):
            sent.append(text)

        async def _set(anchor, status, *, recipient, channel, chat_id, session_id=None, force=False):
            reacts.append((session_id, status))
            return True
        monkeypatch.setattr(shared, "_wa_send_raw", _raw)
        monkeypatch.setattr(rs, "set_status", _set)
        monkeypatch.setattr(audience, "level_for", lambda p, t=None: "technical")
        monkeypatch.setattr(stk, "_hdr", lambda repo: {"Authorization": "token x"})
        monkeypatch.setattr(httpx, "get", gh.get)
        monkeypatch.setattr(httpx, "patch", gh.patch)
        monkeypatch.setattr(httpx, "post", gh.post)
        return store
    return setup, sent, reacts


def test_child_merged_into_open_parent_then_parent_merged(mf_env):
    setup, sent, reacts = mf_env
    gh = _GH([_pr(134, "fix/templates", "newversion")])
    store = setup({"s135": _sess("s135"), "s134": _sess("s134")},
                  [{"session_id": "s135", "pr_url": P135}, {"session_id": "s134", "pr_url": P134}], gh)
    out = asyncio.run(mfs.handle_pull_request(_merged(135, "fix/editor", "fix/templates")))
    assert out[0]["decision"] == "into_parent"
    assert sent == ["↪️ acmev1#135 was merged into the branch of acmev1#134, not into newversion. Its "
                    "changes are now inside acmev1#134, which is still open — merge acmev1#134 to ship them."]
    assert reacts == [] and "final" not in store.sessions["s135"]["data"]["merge_final"]
    sent.clear()
    gh.open = []   # #134 merged into newversion
    asyncio.run(mfs.handle_pull_request(_merged(134, "fix/templates", "newversion")))
    assert store.sessions["s135"]["data"]["merge_final"]["final"] == "merged"
    assert any(t.startswith("🟣 acmev1#134 was merged into newversion, so the changes of acmev1#135")
               for t in sent)


def test_parent_merged_retargets_child_and_tells_its_request(mf_env):
    setup, sent, _ = mf_env
    gh = _GH([_pr(135, "squadcode/editor", "squadcode/templates")])
    setup({"s135": _sess("s135", lang="ar"), "s134": _sess("s134")},
          [{"session_id": "s135", "pr_url": P135}, {"session_id": "s134", "pr_url": P134}], gh)
    asyncio.run(mfs.handle_pull_request(_merged(134, "squadcode/templates", "newversion")))
    assert gh.patches[0][1] == {"base": "newversion"}
    assert any(t.startswith("↪️ acmev1#135 صار هدفه newversion") for t in sent)


def test_decide_into_parent_keeps_sibling_merge_from_closing():
    mf, k = {}, "k1"
    d, mf = mfs.decide(mf, [P134, P135], k, P135, {"merged": True, "into_parent": P134})
    assert d == "into_parent"
    d, mf = mfs.decide(mf, [P134, P135], "k2", P134, {"merged": True})
    assert d == "wait"


# ── legacy_ready ────────────────────────────────────────────────────────
MSG = "✅ *CI passed!*\nAll tests passed successfully.\n🔗 PR ready to merge: " + V1


def _held_spec(u):
    return {"id": "spec_hby1xd", "tenant_id": "t", "project_id": "p_v1",
            "analysis": {"reproduce_verify": {"action": "unproven", "detail": "fix unproven"}}}


def test_mapped_held_pr_gets_honest_notice_not_ready():
    out = asyncio.run(lr.gate_notice(V1, MSG, find=_held_spec, draft=lambda u: 1 / 0))
    assert "ready to merge" not in out and "stays a draft" in out and out.startswith("⏳ CI passed")


def test_mapped_without_gate_record_is_held_until_checks_pass():
    sp = lambda u: {"id": "spec_x", "tenant_id": "t", "project_id": "p", "analysis": {}}  # noqa: E731
    out = asyncio.run(lr.gate_notice(V1, MSG, find=sp, draft=lambda u: False))
    assert "ready to merge" not in out and "Squad's checks have not finished yet" in out
    green = lambda u: {"id": "spec_x", "project_id": "p", "analysis": {"sg_build:p": {"verdict": "green"}}}  # noqa: E731
    from v2.orchestration import success_gate as sg
    if sg.builds_of({"sg_build:p": {"verdict": "green"}}).get("p"):
        assert asyncio.run(lr.gate_notice(V1, MSG, find=green)) == MSG


def test_mapped_ready_pr_keeps_legacy_text():
    async def _ok(an, gate, prs, msg, **k):
        return msg, prs
    gated = lambda u: {**_held_spec(u), "analysis": {"success_gate": {"status": "verified", "positive": True}}}  # noqa: E731
    assert asyncio.run(lr.gate_notice(V1, MSG, find=gated, notice=_ok)) == MSG


def test_unmapped_draft_never_ready_and_unknown_fails_closed():
    d = asyncio.run(lr.gate_notice(V1, MSG, find=lambda u: None, draft=lambda u: True, tail="🔗 CI run: X"))
    assert "ready to merge" not in d and "still a draft" in d and d.endswith("🔗 CI run: X")
    u = asyncio.run(lr.gate_notice(V1, MSG, find=lambda u: None, draft=lambda u: None))
    assert "ready to merge" not in u
    ar = asyncio.run(lr.gate_notice(V1, MSG, lang="ar", find=lambda u: None, draft=lambda u: True))
    assert "مسودة" in ar


def test_unmapped_open_non_draft_keeps_legacy_text():
    assert asyncio.run(lr.gate_notice(V1, MSG, find=lambda u: None, draft=lambda u: False)) == MSG


def test_check_run_notice_builds_pr_url(monkeypatch):
    seen = []

    async def _gn(url, msg, **k):
        seen.append(url)
        return "X"
    monkeypatch.setattr(lr, "gate_notice", _gn)
    assert asyncio.run(lr.check_run_notice("Acme/acmev1", [{"number": 123}], "m")) == "X"
    assert seen == [V1]
    assert asyncio.run(lr.check_run_notice("Acme/acmev1", [], "m")) == "m"
