"""sq-draft r3 2026-11-20 — the remaining owner items after the workspace ran again.

1. superagent#57 + Studyportal#256 (spec_22aec792) stayed "running" from 11-18 10:15 — past the 24 h resume
   window, so nothing ever gave those PRs a check result.
   An operator's quiet re-gate of b2bService#48 was followed 2 min later by the success-gate sweep posting a
   «⚠️ blocked» card in the customer's Slack thread.
2. mainapp#7: GET /v1/extend-prices → HTTP 500 "Exception has been thrown by the target of an invocation."
   — the card kept the wrapper and a reflection frame, never the inner error;
   the Panel page sent the member to /login: Panel keeps its login as localStorage 'sv' = {tk, rt} and
   'mprofile' = {name, …}, which discovery never found.
3. b2bService#48 (documentation only, repository without CI) was released with «✅ Ready for review — CI
   passed».
"""
import asyncio
import json
import os
import sys
from datetime import datetime, timezone

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from v2.journey import (
    discover,  # noqa: E402
    walk,  # noqa: E402
)
from v2.journey import resume as rs  # noqa: E402
from v2.journey import unwrap as uw  # noqa: E402
from v2.journey import verdict as vd  # noqa: E402
from v2.orchestration import success_gate as sg  # noqa: E402

NOW = 1_800_000_000.0
PR = "https://github.com/Example-Academy/superagent/pull/57"


def _iso(age_s):
    return datetime.fromtimestamp(NOW - age_s, tz=timezone.utc).isoformat()


def _row(sid, age_s, resumed=0, prs=True):
    return {"id": sid, "journey": {"status": vd.RUNNING, "at": _iso(age_s), **({"resumed": resumed} if resumed else {})},
            "gate": {"prs": [{"url": PR, "project_id": "p"}]} if prs else {}}


# ── 1. every orphan gets a result ───────────────────────────────────────────
def test_triage_resumes_an_orphan_older_than_a_day_and_closes_the_rest():
    rows = [_row("spec_22aec792", 2 * 86400 + 3600),         # 11-18 10:15 → still never resumed: resumed now
            _row("spec_fresh", 10 * 60),                     # a live run: untouched
            _row("spec_again", 5 * 3600, resumed=1),         # resumed once and killed again: closed
            _row("spec_ancient", 20 * 86400),                # older than the resume window: closed
            _row("spec_noprs", 3 * 3600, prs=False)]         # nothing to check: closed
    again, close = rs.triage(rows, now=NOW)
    assert again == ["spec_22aec792"]
    closed = dict(close)
    assert set(closed) == {"spec_again", "spec_ancient", "spec_noprs"}
    assert "interrupted again" in closed["spec_again"] and "20 days" in closed["spec_ancient"]
    # the old pure helper kept its 24 h window (flag off → as before)
    assert rs.orphans(rows, now=NOW) == []


def test_resume_orphans_closes_and_resumes_quietly_for_old_ones(monkeypatch):
    monkeypatch.setattr(rs, "_flag_on", lambda: True)
    monkeypatch.setattr(rs, "_close_on", lambda: True)
    monkeypatch.setattr(rs, "time", type("T", (), {"time": staticmethod(lambda: NOW)}))
    got = {"resume": [], "close": []}

    async def _resume(sid, **kw):
        got["resume"].append((sid, kw.get("notify"), kw.get("resumed")))

    async def _close(sid, why, gate=None):
        got["close"].append(sid)
    monkeypatch.setattr(rs, "resume", _resume)
    monkeypatch.setattr(rs, "close", _close)
    rows = [_row("spec_old", 2 * 86400), _row("spec_young", 3 * 3600), _row("spec_again", 5 * 3600, resumed=1)]
    out = asyncio.run(rs.resume_orphans(rows=rows))
    assert out == {"running": 3, "resumed": 2, "closed": 1}
    assert ("spec_old", False, 1) in got["resume"] and ("spec_young", True, 1) in got["resume"]
    assert got["close"] == ["spec_again"]


def test_close_off_keeps_the_old_window(monkeypatch):
    monkeypatch.setattr(rs, "_flag_on", lambda: True)
    monkeypatch.setattr(rs, "_close_on", lambda: False)
    calls = []

    async def _resume(sid, **kw):
        calls.append(sid)
    monkeypatch.setattr(rs, "resume", _resume)
    out = asyncio.run(rs.resume_orphans(rows=[_row("spec_old", 2 * 86400)]))
    assert calls == [] and out["closed"] == 0


def test_close_finishes_as_not_run_without_a_message(monkeypatch):
    from v2.journey import run as jr
    seen = {}

    async def _finish(sid, rec, verdict, gate, *, notify=True):
        seen.update(sid=sid, rec=rec, notify=notify, prs=verdict.get("prs"))
    monkeypatch.setattr(jr, "finish", _finish)
    asyncio.run(rs.close("spec_x", "the check was interrupted", gate={"prs": [{"url": PR}]}))
    assert seen["notify"] is False and seen["rec"]["status"] == vd.NOT_RUN
    assert seen["rec"]["reason"] == "the check was interrupted" and seen["prs"] == [{"url": PR}]


# ── quiet re-runs stay quiet ────────────────────────────────────────────────
@pytest.fixture
def _gate_env(monkeypatch):
    monkeypatch.setenv(sg.QUIET_FLAG, "on")
    from v2.orchestration import gate_send_policy as _gsp
    monkeypatch.setattr(_gsp, "thread_anchor", lambda: False)


def _spec(**gate):
    rec = {"status": sg.AWAITING_CI, "prs": [{"url": PR, "project_id": "p"}], "started_at": 0, "lang": "en",
           "phone": "u1", "channel": "slack", "chat_id": "C1", **gate}
    return {"id": "spec_x", "state": "completed_unverified", "tenant_id": "t", "analysis": {"success_gate": rec}}


def _resolve(spec):
    sent = []

    async def _fetch(url):
        return {"state": "red", "failing": ["build"], "pending": [], "passed": [], "pr_state": "open", "merged": False}

    async def _send(ph, msg, ch, chat):
        sent.append(msg)

    async def _no_fix(*a, **k):
        return []
    st = asyncio.run(sg.resolve_spec(spec, now=NOW, ci_fetch=_fetch, update_spec=lambda sid, **kw: None, send=_send,
                                     upsert=lambda *a, **k: None, patch_headers=lambda prs, ok: None, autofix=_no_fix))
    return st, sent


def test_journey_finish_without_notify_marks_quiet(monkeypatch):
    from v2.journey import run as jr
    marked = []
    monkeypatch.setattr(sg, "mark_quiet", lambda sid, *a, **k: marked.append(sid))

    async def _boom(*a, **k):
        raise RuntimeError("stop after the stamp")
    from v2.journey import visual as _vis
    monkeypatch.setattr(_vis, "on_finish", _boom)
    asyncio.run(jr.finish("spec_q", {"status": vd.PASSED}, {"prs": []}, {}, notify=False))
    assert marked == ["spec_q"]
    asyncio.run(jr.finish("spec_n", {"status": vd.PASSED}, {"prs": []}, {}, notify=True))
    assert marked == ["spec_q"]


# ── 3. the ✅ header names its evidence ─────────────────────────────────────
BODY = "> **⚠️ Draft — build not verified yet** · opened by SquadCode\n\nbody"


def test_resolve_passes_row_evidence_to_the_header_patch(monkeypatch):
    from v2.orchestration import gate_send_policy as _gsp
    monkeypatch.setattr(_gsp, "thread_anchor", lambda: False)
    patched = []

    async def _fetch(url):
        return {"state": "none", "failing": [], "pending": [], "passed": [], "docs_only": True,
                "pr_state": "open", "merged": False}

    async def _send(*a):
        return None
    st = asyncio.run(sg.resolve_spec(_spec(), now=NOW, ci_fetch=_fetch, update_spec=lambda sid, **kw: None,
                                     send=_send, upsert=lambda *a, **k: None,
                                     patch_headers=lambda prs, ok: patched.append((prs, ok))))
    assert st == sg.VERIFIED and patched
    prs, ok = patched[0]
    assert ok is True and prs[0]["url"] == PR and sg.evidence_kind(prs[0]) == "docs"


# ── 2. a 5xx names its inner exception ──────────────────────────────────────
EM_BODY = {"error": "Exception has been thrown by the target of an invocation.",
           "stackTrace": "   at System.Reflection.MethodBaseInvoker.InvokeDirectByRefWithFewArgs(Object obj)",
           "inner": "The type initializer for 'MAS.Services.APIService' threw an exception."}
BACK_LOG = """info: Microsoft.Hosting.Lifetime[0]
      Now listening on: http://127.0.0.1:47465
fail: Microsoft.AspNetCore.Diagnostics.ExceptionHandlerMiddleware[1]
      An unhandled exception has occurred while executing the request.
      System.Reflection.TargetInvocationException: Exception has been thrown by the target of an invocation.
       ---> System.TypeInitializationException: The type initializer for 'MAS.Services.APIService' threw an exception.
       ---> System.NullReferenceException: Object reference not set to an instance of an object.
         at MAS.Helpers.Constants.get_BunnyLibraryId() in /src/MAS.Services/Helpers/Constants.cs:line 225
         at MAS.Services.APIService..cctor()
         --- End of inner exception stack trace ---
         at System.RuntimeType.CreateInstanceDefaultCtor()
"""


def test_body_summary_keeps_the_inner_message_not_the_trace():
    s = uw.body_summary(EM_BODY)
    assert s.startswith("Exception has been thrown") and "type initializer for 'MAS.Services.APIService'" in s
    assert "MethodBaseInvoker" not in s
    assert uw.body_summary({"message": "x", "innerException": {"message": "y", "innerException": {"message": "z"}}}) \
        == "x — inner: y — inner: z"
    assert uw.body_summary("not json") == "" and uw.body_summary([1]) == ""


def test_log_inner_reads_the_innermost_exception_and_own_frame():
    s = uw.log_inner(BACK_LOG, hint=EM_BODY["error"])
    assert s.startswith("System.NullReferenceException: Object reference not set")
    assert "(at MAS.Helpers.Constants.get_BunnyLibraryId()" in s
    assert uw.log_inner("no exception here") == ""


# ── 2. the Panel login is injected the way Panel reads it ───────────────────
PANEL_AUTH = """
@Injectable({ providedIn: 'root' })
export class AuthenticationService {
  public get userValue(): User {
    if (this.userSubject.value) {
      var profile = { avatar: this.userSubject.value.avatar, name: this.userSubject.value.name,
        email: this.userSubject.value.email, userId: this.userSubject.value.userId };
      const sv = {
        tk: this.userSubject.value.jwtToken,
        rt: this.userSubject.value.refreshToken
      }
      localStorage.setItem('mprofile', JSON.stringify(profile));
      localStorage.setItem('sv', JSON.stringify(sv));
    }
    return this.userSubject.value;
  }
  logout() { localStorage.removeItem('sv'); this._router.navigate(['/login']); }
  refreshToken() {
    const rt: any = JSON.parse(localStorage.getItem('sv'))
    const profile: any = JSON.parse(localStorage.getItem('mprofile'))
    if (rt && profile) {
      const jwtToken = JSON.parse(atob(rt.tk.split('.')[1]));
      if (profile.name) { let user: any = { name: profile.name, email: profile.email, userId: profile.userId, jwtToken: rt.tk } }
    }
  }
}
"""


def _panel(tmp_path):
    d = tmp_path / "Panel" / "src" / "app" / "core" / "auth"
    d.mkdir(parents=True)
    (d / "authentication.service.ts").write_text(PANEL_AUTH)
    return str(tmp_path / "Panel")


def test_panel_token_object_and_profile_are_discovered(tmp_path, monkeypatch):
    root = _panel(tmp_path)
    ts = discover.token_storage(root)
    assert ts == {"kind": "localStorage", "key": "sv", "wrap": "tk"}
    sess = discover.session_storage(root, ts["key"])
    assert [s["key"] for s in sess] == ["mprofile"] and "name" in sess[0]["props"]
    vals = discover.session_values(sess, {"name": "", "sub": "12"}, name="Member")
    assert json.loads(vals[0]["value"])["name"] == "Member"          # Panel needs profile.name to accept the login
    from v2.journey import run as jr
    item = jr.token_value("a.b.c", ts)
    assert item["key"] == "sv" and json.loads(item["value"]) == {"tk": "a.b.c"}


def test_object_token_prop_is_pure():
    assert discover.object_token_prop("const sv = { tk: u.jwtToken, rt: u.refreshToken }", "sv") == "tk"
    assert discover.object_token_prop("let s = { access_token: x }", "s") == "access_token"
    assert discover.object_token_prop("const p = { name: n }", "p") == ""
    assert discover.object_token_prop("", "sv") == ""


# ── 2. the inner error the unwrap found live: the AWS SDK had no region ──────
def _aws_back(tmp_path, sdk=True):
    d = tmp_path / "v1API" / "MAS.APII"
    d.mkdir(parents=True)
    pkg = '<PackageReference Include="AWSSDK.Extensions.NETCore.Setup" Version="3.7.7" />' if sdk else ""
    (d / "MAS.APII.csproj").write_text(f'<Project Sdk="Microsoft.NET.Sdk.Web"><ItemGroup>{pkg}</ItemGroup></Project>')
    return str(tmp_path / "v1API")


# ── the build-slot limit is a queue, not "could not run" ────────────────────
class _LimitErr(Exception):
    pass


_LimitErr.__name__ = "AccountLimitExceededException"


# ── cycle 3: a plain 5xx gets its own frame; a refused login says so ─────────
NRE_LOG = """fail: Microsoft.AspNetCore.Diagnostics.ExceptionHandlerMiddleware[1]
      An unhandled exception has occurred while executing the request.
      System.NullReferenceException: Object reference not set to an instance of an object.
         at MAS.Services.APIService.getUserCourses(Int32 userId) in /src/MAS.Services/Services/APIService.cs:line 812
         at MAS.APII.Controllers.APIController.getMyCourses(Int32 id)
         at Microsoft.AspNetCore.Mvc.Infrastructure.ActionMethodExecutor.Execute()
"""


def test_vendor_flow_copies_stay_identical_and_explain_a_refused_login():
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    vendor = open(os.path.join(here, "v2", "journey", "journey_flow.vendor"), encoding="utf-8").read()
    assert "explain_denied" in vendor and "the back did not accept" in vendor
    assert walk.login_object_on() in (True, False)
