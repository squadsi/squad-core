"""sq-pr159-buildfix (Alex 2026-11-25, acmev1#159): why Squad's build fixer could not fix three simple C#
compile errors, and the buildfix-errors-first fixes (error-first digest from the full log.NET OOM = infra +
bigger box, converging fixer gets more rounds, per-error-kind hints, never silence the build)."""
from __future__ import annotations

import asyncio

import pytest

from agent.ci import buildfix_errors as bfe

P = "/codebuild/output/src4178396826/src/"
WARN = (P + "ACA.Services/DTO/WebsiteDTO.cs(522,23): warning CS0108: 'BlogDesignDTO.cardBackgroundColor' hides "
        "inherited member. [" + P + "ACA.Services/Services.csproj]\n")
E_FUNNEL = (P + "ACA.Services/Services/FunnelUpsellService.cs(115,38): error CS1061: 'ACA_FUN_Funnel' does not "
            "contain a definition for 'testMode' and no accessible extension method 'testMode' accepting a first "
            "argument of type 'ACA_FUN_Funnel' could be found (are you missing a using directive or an assembly "
            "reference?) [" + P + "ACA.Services/Services.csproj]\n")
E_SETTINGS = (P + "ACA.Services/Services/FunnelUpsellService.cs(123,39): error CS1061: 'ACA_DEF_Settings' does not "
              "contain a definition for 'testMode' [" + P + "ACA.Services/Services.csproj]\n")
E_WANT = (P + "ACA.Services/Services/PaymentsService.cs(6125,30): error CS0103: The name 'wantTest' does not exist "
          "in the current context [" + P + "ACA.Services/Services.csproj]\n")
E_AMBIG = (P + "ACA.Services/Services/PaymentsService.cs(6093,20): error CS0104: 'PaymentMethod' is an ambiguous "
           "reference between 'ACA.Models.PaymentMethod' and 'Stripe.PaymentMethod' [" + P + "ACA.Services/Services.csproj]\n")
OOM = ("/root/.dotnet/sdk/8.0.427/Roslyn/Microsoft.CSharp.Core.targets(85,5): error :    at System.Threading."
       "ThreadPoolWorkQueue.Dispatch() [ACA.Data/Data.csproj]\n"
       "/root/.dotnet/sdk/8.0.427/Roslyn/Microsoft.CSharp.Core.targets(85,5): error : Process terminated. "
       "System.OutOfMemoryException: Exception of type 'System.OutOfMemoryException' was thrown. [ACA.Data/Data.csproj]\n")


@pytest.fixture
def flags(monkeypatch):
    vals = {}

    def fake(name, default=None, *a, **k):
        return vals.get(name, default)
    monkeypatch.setattr("flags.service.env_or_flag", fake)
    return vals


# ── the live #159 log shape: 4,089 warnings, the errors inline + repeated in the summary ─────────────────────

def _live_log() -> str:
    return WARN * 400 + E_WANT + E_AMBIG + WARN * 400 + E_FUNNEL + E_SETTINGS + "Build FAILED.\n" + WARN * 50 + \
        E_WANT + E_AMBIG + E_FUNNEL + E_SETTINGS + "    4089 Warning(s)\n    4 Error(s)\n"


def test_digest_lists_every_error_repo_relative_once():
    d = bfe.error_digest(_live_log())
    lines = d.splitlines()
    assert lines[0].startswith("[errors] 4 distinct compiler error(s)")
    assert lines[1].startswith("ACA.Services/Services/PaymentsService.cs(6125,30): error CS0103: The name 'wantTest'")
    assert "ACA.Services/Services/FunnelUpsellService.cs(115,38): error CS1061" in d
    assert "codebuild/output" not in d and "csproj]" not in d and "warning CS" not in d


def test_old_tail_window_missed_the_errors_digest_feeds_the_must_fix_list(flags):
    from agent.ci import preflight as pf
    tail = "...\n" + _live_log()[-4000:]
    assert pf._extract_failing_errors("...\n" + WARN * 30) == []  # warnings only → nothing to fix (iteration 1)
    full = pf._extract_failing_errors(bfe.error_digest(_live_log()) + "\n" + tail)
    assert {(e.file, e.line) for e in full} >= {
        ("ACA.Services/Services/PaymentsService.cs", 6125), ("ACA.Services/Services/PaymentsService.cs", 6093),
        ("ACA.Services/Services/FunnelUpsellService.cs", 115), ("ACA.Services/Services/FunnelUpsellService.cs", 123)}


def test_digest_caps_and_ignores_sdk_and_stack_lines():
    assert bfe.error_digest(OOM) == ""
    many = "".join(f"src/a{i}.ts(1,1): error TS2304: Cannot find name 'x{i}'.\n" for i in range(60))
    d = bfe.error_digest(many, max_lines=10)
    assert d.splitlines()[0].startswith("[errors] 60 distinct") and d.endswith("[errors] … 50 more")


def test_dotnet_oom_is_infra_not_code():
    assert bfe.dotnet_oom(OOM) and bfe.infra_only(OOM)
    assert not bfe.infra_only(OOM + E_FUNNEL)  # real errors present → the fixer still works on them
    assert not bfe.infra_only(_live_log())


def test_progress_only_when_strictly_fewer_errors():
    four = E_WANT + E_AMBIG + E_FUNNEL + E_SETTINGS
    assert bfe.progress(four, E_FUNNEL + E_SETTINGS)
    assert bfe.progress(OOM, E_FUNNEL)  # first real error list after an infra-only run
    assert not bfe.progress(E_FUNNEL + E_SETTINGS, E_FUNNEL + E_SETTINGS)
    assert not bfe.progress(E_FUNNEL, E_FUNNEL + E_SETTINGS)
    assert not bfe.progress(E_FUNNEL, "")


def test_hints_per_error_kind():
    from agent.ci import preflight as pf
    h = bfe.hints(pf._extract_failing_errors(E_FUNNEL + E_WANT + E_AMBIG))
    assert "ADD \u0060testMode\u0060 to the \u0060ACA_FUN_Funnel\u0060 class" in h and "database migration" in h
    assert "do NOT delete the feature's use of \u0060testMode\u0060" in h
    assert "\u0060wantTest\u0060 is used where it is not declared" in h
    assert "\u0060PaymentMethod\u0060 is ambiguous (ACA.Models.PaymentMethod vs Stripe.PaymentMethod)" in h
    assert "NEVER silence the build" in h and ".csproj" in h
    assert "NEVER silence" in bfe.hints([])


# ── the self-heal loop ─────────────────────────────────────────────────────────────────────────────────────────

class _R:
    def __init__(self, passed, err=""):
        self.passed, self.error_output, self.duration_seconds = passed, err, 1


def _run_loop(monkeypatch, builds, *, max_iterations=3):
    from agent.ci import preflight as pf
    seq = list(builds)
    calls = {"fix": 0, "tasks": []}

    async def fake_build(cwd, cmd, **k):
        return seq.pop(0)

    async def fake_fix(cwd, fix_task, project_id):
        calls["fix"] += 1
        calls["tasks"].append(fix_task)
        return ["ACA.Services/S.cs"]
    monkeypatch.setattr("integrations.build_runner.run_build", fake_build)
    monkeypatch.setattr(pf, "_inline_fix", fake_fix)
    monkeypatch.setattr(pf, "_sib_guard", lambda cwd, fixed: fixed)
    monkeypatch.setattr("integrations.codebuild.enabled", lambda **k: True)
    out = asyncio.run(pf._verify_with_ratchet(cwd="/tmp", project_id="", original_task="t", phase="build",
                                              command="dotnet build x.sln", max_iterations=max_iterations,
                                              on_status=None))
    return out, calls


def _errs(n, tag=""):
    return "".join(P + f"ACA.Services/S.cs({i + 1},1): error CS0103: The name 'v{i}{tag}' does not exist in the "
                   "current context\n" for i in range(n))


def test_converging_fixer_gets_more_rounds_and_goes_green(flags, monkeypatch):
    (ok, _e, _t, iters, _m), calls = _run_loop(monkeypatch, [_R(False, _errs(9)), _R(False, _errs(6)),
                                                              _R(False, _errs(4)), _R(False, _errs(2)), _R(True)])
    assert ok and iters == 4 and calls["fix"] == 4
    assert "### How to fix these errors" in calls["tasks"][0]


def test_extra_rounds_are_bounded(flags, monkeypatch):
    builds = [_R(False, _errs(20 - i)) for i in range(12)]
    (ok, _e, _t, iters, _m), _c = _run_loop(monkeypatch, builds)
    assert not ok and iters == 3 + bfe.EXTRA_ITERATIONS


def test_not_converging_stops_at_max(flags, monkeypatch):
    builds = [_R(False, _errs(3, t)) for t in ("a", "b", "c", "d", "e")]
    (ok, _e, _t, iters, _m), _c = _run_loop(monkeypatch, builds)
    assert not ok and iters == 3


# ── a held PR Squad itself took out of draft goes back to draft; a person's «ready» is kept ─────

class _GH:
    def __init__(self, pr, timeline):
        self.pr, self.tl, self.posts, self.patched = pr, timeline, [], []

    def get(self, url, headers=None, timeout=None):
        data = self.tl if "/timeline" in url else self.pr

        class R:
            def json(self):
                return data
        return R()

    def patch(self, url, headers=None, json=None, timeout=None):
        self.patched.append(json)

    def post(self, url, headers=None, json=None, timeout=None):
        self.posts.append(json)


BOT = {"login": "squadcodeai[bot]", "type": "Bot"}
ALEX = {"login": "alex-acad", "type": "User"}
V2_42 = "https://github.com/Acme/v2/pull/42"
HELD = {"ready": False, "reasons": [{"kind": "journey_not_run"}, {"kind": "ci_red"}]}


def _pr42():
    return {"draft": False, "node_id": "PR_42", "body": "> **x** · opened by SquadCode\nbody", "state": "open"}


def test_live_v2_42_held_after_bot_ready_goes_back_to_draft(flags):
    from v2.orchestration import pr_ready_gate as prg
    h = _GH(_pr42(), [{"event": "ready_for_review", "actor": BOT, "created_at": "2026-11-25T09:38:58Z"}])
    res = prg.apply_one(V2_42, HELD, section="", hdr={"a": "b"}, http=h)
    assert res.get("redrafted") is True
    assert "convertPullRequestToDraft" in h.posts[0]["query"] and h.posts[0]["variables"] == {"id": "PR_42"}


def test_ready_pr_or_draft_or_merged_untouched(flags):
    from v2.orchestration import pr_ready_gate as prg
    tl = [{"event": "ready_for_review", "actor": BOT}]
    h = _GH(_pr42(), tl)
    assert not prg.apply_one(V2_42, {"ready": True}, hdr={"a": "b"}, http=h).get("redrafted") and not h.posts
    h2 = _GH({**_pr42(), "draft": True}, tl)
    prg.apply_one(V2_42, HELD, hdr={"a": "b"}, http=h2)
    assert not h2.posts
    h3 = _GH({**_pr42(), "merged": True, "state": "closed"}, tl)
    assert not prg.apply_one(V2_42, HELD, hdr={"a": "b"}, http=h3).get("redrafted")


def test_last_ready_actor_and_bot_identity():
    from v2.orchestration import pr_ready_gate as prg
    assert prg.last_ready_actor([]) is None
    assert prg.last_ready_actor([{"event": "ready_for_review", "actor": BOT}, {"event": "convert_to_draft"}]) is None
    assert prg.is_squad_bot(BOT) and not prg.is_squad_bot(ALEX)
    assert not prg.is_squad_bot({"login": "dependabot[bot]", "type": "Bot"})


# ── live 12:05 (repair #2): «error : Out of memory.» was not recognised → the fixer emptied 3 Designer files ─────

OOM2 = ("/root/.dotnet/sdk/8.0.427/Roslyn/Microsoft.CSharp.Core.targets(85,5): error : Out of memory. [ACA.Data/Data.csproj]\n"
        "/root/.dotnet/sdk/8.0.427/Roslyn/Microsoft.CSharp.Core.targets(85,5): error : Process terminated.  "
        "[ACA.Data/Data.csproj]\n    0 Warning(s)\n    2 Error(s)\n")


def test_roslyn_out_of_memory_variant_is_infra():
    assert bfe.dotnet_oom(OOM2) and bfe.infra_only(OOM2)


class _Run:
    def __init__(self, numstat, old_lines=0):
        self.numstat, self.old, self.calls = numstat, old_lines, []

    def __call__(self, argv, cwd=None, deadline_seconds=None):
        self.calls.append(argv)

        class R:
            pass
        r = R()
        r.stdout = self.numstat if argv[1] == "diff" else ("x\n" * self.old if argv[1] == "show" else "")
        return r


def test_protect_reverts_generated_migration_files_and_gutting(flags):
    d = "ACA.Data/Migrations/20261126100000_AddPaymentMode.Designer.cs"
    fixed = [d, "ACA.Data/Models/ACA_DEF_Settings.cs", "ACA.Services/Services/Big.cs"]
    run = _Run(f"2\t28915\t{d}\n3\t0\tACA.Data/Models/ACA_DEF_Settings.cs\n1\t900\tACA.Services/Services/Big.cs\n",
               old_lines=1000)
    out = bfe.protect("/ws", fixed, run=run)
    assert out == ["ACA.Data/Models/ACA_DEF_Settings.cs"]
    assert run.calls[-1] == ["git", "checkout", "--", d, "ACA.Services/Services/Big.cs"]
    assert bfe.generated("ACA.Data/Migrations/ApplicationDbContextModelSnapshot.cs")
    assert not bfe.generated("ACA.Data/Migrations/20261126100000_AddPaymentMode.cs")


def test_loop_reverts_designer_edit_before_building(flags, monkeypatch):
    from agent.ci import preflight as pf
    seen = []
    monkeypatch.setattr(bfe, "protect", lambda cwd, fixed, run=None: seen.append(list(fixed)) or
                        [f for f in fixed if not bfe.generated(f)])

    async def fake_fix(cwd, fix_task, project_id):
        return ["ACA.Data/Migrations/X.Designer.cs"]
    builds = [_R(False, _errs(2))]

    async def fake_build(cwd, cmd, **k):
        return builds.pop(0)
    monkeypatch.setattr("integrations.build_runner.run_build", fake_build)
    monkeypatch.setattr(pf, "_inline_fix", fake_fix)
    monkeypatch.setattr(pf, "_sib_guard", lambda cwd, fixed: fixed)
    monkeypatch.setattr("integrations.codebuild.enabled", lambda **k: True)
    ok, _e, _t, iters, _m = asyncio.run(pf._verify_with_ratchet(
        cwd="/tmp", project_id="", original_task="t", phase="build", command="dotnet build x.sln",
        max_iterations=3, on_status=None))
    assert not ok and iters == 1 and seen == [["ACA.Data/Migrations/X.Designer.cs"]]  # only edit reverted → stop
