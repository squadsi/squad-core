"""Super-admin bypass of the "strip newly-added sensitive deploy/CI/infra files"
boundary (security/superadmin_deploy.py) + its rails. Everything is mocked: no
DB, no GitHub, no LLM."""
from __future__ import annotations

import asyncio
import inspect
import json

import pytest

from security import superadmin_deploy as sa

ADMIN = "boss@squad.example"
WF = ".github/workflows/deploy.yml"
EB = ".ebextensions/01.config"


# ── fakes ──────────────────────────────────────────────────────────────────

class _Store:
    """In-memory v2_sessions with data deep-merge (like db.update_v2_session)."""

    def __init__(self):
        self.rows: dict[str, dict] = {}

    def get(self, sid):
        row = self.rows.get(sid)
        return json.loads(json.dumps(row)) if row else None

    def update(self, sid, **kw):
        row = self.rows.setdefault(sid, {"id": sid, "data": {}})
        for k, v in kw.items():
            if k == "data":
                row.setdefault("data", {}).update(json.loads(json.dumps(v)))
            else:
                row[k] = v


@pytest.fixture
def env(monkeypatch):
    from v2.orchestration import session_manager

    store = _Store()
    monkeypatch.setattr(session_manager, "get_session_by_id", store.get)
    monkeypatch.setattr(session_manager, "update", store.update)
    audits: list[dict] = []
    import audit.logger as audit_logger
    monkeypatch.setattr(audit_logger, "log", lambda **kw: audits.append(kw))
    monkeypatch.setenv("SQ_SUPER_ADMIN_EMAILS", ADMIN)
    users = {"971500000001": {"email": ADMIN}, "u_web_admin": {"email": ADMIN},
             "971500000002": {"email": "customer@acme.example"}}
    calls: list[str] = []

    def _get_user(key):
        calls.append(key)
        return users.get(key)

    import identity.resolver as resolver
    monkeypatch.setattr(resolver, "get_user", _get_user)
    return {"store": store, "audits": audits, "resolver_calls": calls}


def _intake(store, sid, phone, channel="whatsapp"):
    store.rows[sid] = {"id": sid, "phone": phone, "data": {}}
    sess = store.get(sid)
    sa.stamp_intake_requester(sess, phone=phone, channel=channel)
    return sess


def _split(sid, files=(WF, EB), branch="squad/20261020-ci", default="main"):
    return sa.split_for_commit(list(files), session_id=sid, repo_full="acme/api",
                               branch=branch, default_branch=default)


# ── intake stamp ───────────────────────────────────────────────────────────

def test_intake_stamps_super_admin_requester(env):
    sess = _intake(env["store"], "s1", "971500000001")
    stamp = env["store"].get("s1")["data"]["requester"]
    assert stamp["super_admin"] is True and stamp["email"] == ADMIN
    assert sess["data"]["requester"]["super_admin"] is True


def test_intake_stamps_normal_user_as_non_admin(env):
    _intake(env["store"], "s2", "971500000002")
    stamp = env["store"].get("s2")["data"]["requester"]
    assert stamp["super_admin"] is False and stamp["email"] == "customer@acme.example"


def test_web_channel_resolves_user_id(env):
    _intake(env["store"], "s3", "web:u_web_admin", channel="web")
    assert env["store"].get("s3")["data"]["requester"]["super_admin"] is True


def test_unresolvable_requester_is_non_admin(env):
    _intake(env["store"], "s4", "unknown-slack-id", channel="slack")
    assert env["store"].get("s4")["data"]["requester"]["super_admin"] is False


def test_lookup_failure_is_non_admin(env, monkeypatch):
    import identity.resolver as resolver

    def _boom(_k):
        raise RuntimeError("db down")
    monkeypatch.setattr(resolver, "get_user", _boom)
    _intake(env["store"], "s5", "971500000001")
    assert env["store"].get("s5")["data"]["requester"]["super_admin"] is False


def test_stamp_is_write_once_and_later_click_never_re_resolves(env):
    sess = _intake(env["store"], "s6", "971500000001")
    n_calls = len(env["resolver_calls"])
    # A later non-admin "click" on the same (re-used) session: intake hook runs
    # again with the clicker's identity → stamp untouched.
    sa.stamp_intake_requester(env["store"].get("s6"), phone="971500000002", channel="slack")
    assert env["store"].get("s6")["data"]["requester"]["email"] == ADMIN
    # Commit-time read never consults the resolver (no re-resolution).
    assert sa.requester_for_session("s6")["email"] == ADMIN
    assert _split("s6") == ([], [WF, EB])
    assert len(env["resolver_calls"]) == n_calls
    assert sess["data"]["requester"]["super_admin"] is True


def test_non_admin_stamp_stays_non_admin_after_admin_click(env):
    _intake(env["store"], "s7", "971500000002")
    sa.stamp_intake_requester(env["store"].get("s7"), phone="971500000001")
    assert env["store"].get("s7")["data"]["requester"]["super_admin"] is False
    assert _split("s7") == ([WF, EB], [])


def test_spec_orchestrator_stamps_at_intake():
    from v2.orchestration import spec_orchestrator
    src = inspect.getsource(spec_orchestrator.SpecOrchestrator._handle_new_message)
    head = src[: src.index("_classify_and_persist_scope(")]
    assert "stamp_intake_requester(session, phone=phone, channel=channel)" in head


# ── commit-path strip ──────────────────────────────────────────────────────

def test_normal_user_files_are_stripped(env):
    _intake(env["store"], "n1", "971500000002")
    assert _split("n1") == ([WF, EB], [])
    assert env["audits"] == []


def test_no_session_is_stripped(env):
    assert _split("") == ([WF, EB], [])
    assert _split("missing") == ([WF, EB], [])


def test_super_admin_files_kept_and_audited(env):
    _intake(env["store"], "a1", "971500000001")
    assert _split("a1") == ([], [WF, EB])
    (a,) = env["audits"]
    assert a["action"] == sa.AUDIT_EVENT
    assert a["actor"] == ADMIN and a["target"] == "acme/api"
    assert a["details"]["files"] == [WF, EB] and a["details"]["requester_email"] == ADMIN
    assert env["store"].get("a1")["data"][sa.KEPT_KEY] == sorted([WF, EB])


def test_revoked_admin_email_restores_strip(env, monkeypatch):
    _intake(env["store"], "a3", "971500000001")
    monkeypatch.setenv("SQ_SUPER_ADMIN_EMAILS", "someone.else@squad.example")
    assert _split("a3") == ([WF, EB], [])


@pytest.mark.parametrize("branch", ["main", "feature/x", ""])
def test_never_kept_on_default_or_non_work_branch(env, branch):
    _intake(env["store"], "a4", "971500000001")
    assert _split("a4", branch=branch, default="main") == ([WF, EB], [])
    assert env["audits"][-1]["action"] == sa.AUDIT_EVENT_REFUSED


def test_claude_runner_strip_is_wired_through_split():
    import claude_runner
    src = inspect.getsource(claude_runner.run_claude_code)
    i_split = src.index("_sa_deploy.split_for_commit(")
    i_rm = src.index("for _secret_file in _denied_now:")
    assert i_split < i_rm  # decided BEFORE the git rm loop
    assert "if p not in _head_files and p not in _sa_kept" in src  # post-stage pass too
    assert "_sa_deploy.prepend_warning(_body" in src  # pr_lifecycle body


# ── PR body warning ────────────────────────────────────────────────────────

def test_pr_warning_block_lists_files_and_requester(env):
    _intake(env["store"], "a5", "971500000001")
    _split("a5")
    block = sa.pr_warning_for_session("a5", ["src/app.py"])
    assert sa.WARNING_MARKER in block
    assert f"Added by super-admin request {ADMIN}, review before merge." in block
    assert f"`{WF}`" in block and f"`{EB}`" in block and "src/app.py" not in block
    body = sa.prepend_warning("BODY", block)
    assert body.startswith(sa.WARNING_MARKER) and body.endswith("BODY")
    assert sa.prepend_warning(body, block) == body  # idempotent


def test_no_pr_warning_for_normal_user(env):
    _intake(env["store"], "n2", "971500000002")
    assert sa.pr_warning_for_session("n2", [WF]) == ""


class _FakeResp:
    status_code = 201
    text = ""

    def json(self):
        return {"html_url": "https://github.com/acme/api/pull/7"}


def _fake_client(captured):
    class _C:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, headers=None, json=None):
            captured.append(json)
            return _FakeResp()
    return _C


def test_legacy_create_pr_body_carries_warning(env, monkeypatch):
    import claude_runner
    import pr_lifecycle.pr as prmod

    async def _none(*a, **k):
        return None
    monkeypatch.setattr(prmod, "_find_open_pr", _none)
    captured: list[dict] = []
    monkeypatch.setattr(claude_runner.httpx, "AsyncClient", _fake_client(captured))
    _intake(env["store"], "a6", "971500000001")
    _split("a6")
    meta = {"title": "Add CI", "superadmin_deploy_warning": sa.pr_warning_for_session("a6", [WF])}
    url = asyncio.run(claude_runner._create_pr("acme/api", "squad/x", "add ci", [WF, EB], meta,
                                               "tok", "develop"))
    assert url.endswith("/pull/7")
    body = captured[0]["body"]
    assert body.startswith(sa.WARNING_MARKER)
    assert f"super-admin request {ADMIN}" in body and EB in body


def test_legacy_create_pr_body_unchanged_without_warning(env, monkeypatch):
    import claude_runner
    import pr_lifecycle.pr as prmod

    async def _none(*a, **k):
        return None
    monkeypatch.setattr(prmod, "_find_open_pr", _none)
    captured: list[dict] = []
    monkeypatch.setattr(claude_runner.httpx, "AsyncClient", _fake_client(captured))
    asyncio.run(claude_runner._create_pr("acme/api", "squad/x", "t", ["a.py"], {"title": "x"},
                                         "tok", "develop"))
    assert captured[0]["body"].startswith("🤖 **Auto-generated by Squad**")
    assert sa.WARNING_MARKER not in captured[0]["body"]


def test_final_approval_pr_paths_carry_warning():
    from v2.orchestration import spec_pipeline
    src = inspect.getsource(spec_pipeline._open_pr_after_final_approval)
    assert "_sa_deploy.prepend_warning(body, _sa_deploy.pr_warning_for_session(session, files_changed))" in src
    assert '"superadmin_deploy_warning": _sa_deploy.pr_warning_for_session(session, files_changed)' in src


# ── deploy-scope notice ────────────────────────────────────────────────────

_OOS_MS = {"milestone_id": "ms_1", "session_id": "", "plan": json.dumps(
    {"machine_plan": {"files_to_create": [WF, EB], "files_to_modify": [], "files_to_delete": []}})}


def _mark(ms):
    from v2.orchestration import deploy_scope_notice as d

    async def _ahead(_p, _b):
        return False
    return asyncio.run(d.should_mark_deploy_scope(
        last_ms=ms, project={"id": "p"}, branch="squad/x",
        get_milestone=lambda _mid: None, branch_has_commits_ahead=_ahead))


def test_notice_for_normal_user_as_before(env):
    _intake(env["store"], "n3", "971500000002")
    assert _mark({**_OOS_MS, "session_id": "n3"}) is True


def test_no_notice_for_super_admin_requester(env):
    _intake(env["store"], "a7", "971500000001")
    assert _mark({**_OOS_MS, "session_id": "a7"}) is False


def test_super_admin_resolved_via_milestone_row(env):
    from v2.orchestration import deploy_scope_notice as d
    _intake(env["store"], "a8", "971500000001")
    assert d.requester_superadmin_bypass({"milestone_id": "m"}, lambda _m: {"session_id": "a8"}) is True


# ── no auto-merge with sensitive files ─────────────────────────────────────

def test_sensitive_in_files_shapes():
    class F:
        def __init__(self, n):
            self.filename = n
    got = sa.sensitive_in_files([{"filename": WF}, F(EB), "src/a.py", F("README.md")])
    assert got == [WF, EB]


def _preview_with(monkeypatch, block):
    import approval.preview as pv
    puts: list[str] = []

    async def _files(_r, _n, _t):
        return block
    monkeypatch.setattr(sa, "pr_sensitive_deploy_files", _files)

    class _C:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def put(self, url, headers=None, json=None):
            puts.append(url)

            class R:
                status_code = 200
            return R()
    monkeypatch.setattr(pv.httpx, "AsyncClient", _C)
    return pv, puts


@pytest.mark.parametrize("block", [[WF], None])
def test_preview_merge_refused_with_sensitive_or_unknown_files(monkeypatch, block):
    pv, puts = _preview_with(monkeypatch, block)
    assert asyncio.run(pv.merge_pr("acme/api", 7)) is False
    assert puts == []


def test_preview_merge_allowed_without_sensitive_files(monkeypatch):
    pv, puts = _preview_with(monkeypatch, [])
    assert asyncio.run(pv.merge_pr("acme/api", 7)) is True
    assert len(puts) == 1


def test_preview_confirm_does_not_merge_sensitive_pr(monkeypatch):
    pv, puts = _preview_with(monkeypatch, [EB])
    req = {"id": "r1", "project_id": "p1", "payload": {}, "action": "fix",
           "changes": json.dumps({"branch_name": "squad/x", "repo": "api"})}
    monkeypatch.setattr(pv, "get_request", lambda rid: req)
    monkeypatch.setattr(pv, "_extract_changes", lambda r: {"branch_name": "squad/x", "repo": "api"})

    async def _pr(_r, _b):
        return {"number": 7}
    monkeypatch.setattr(pv, "get_pr_for_branch", _pr)
    monkeypatch.setattr(pv, "clear_pending_preview", lambda rid: None)
    statuses: list[str] = []
    monkeypatch.setattr(pv, "update_status", lambda rid, st, ph: statuses.append(st))
    import identity.resolver as resolver
    monkeypatch.setattr(resolver, "load_json", lambda n: {"p1": {"repos": {"api": "acme/api"}}})
    out = asyncio.run(pv.handle_preview_confirmed("971500000001", rid="r1"))
    assert puts == [] and statuses == ["preview_confirmed"]
    # squad-core: the message goes out through the channel layer (web outbox).
    from channels.registry import enabled_adapters
    web = next(a for a in enabled_adapters() if a.name == "web")
    sent = [m["text"] for m in web.list(to="971500000001")]
    assert "NOT auto-merged" in (out.get("reply") or "") or any("NOT auto-merged" in t for t in sent)
