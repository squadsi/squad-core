"""sq-why-draft (owner 2026-11-24 «مشكلتي إنو لسا بيطلع draft»): a built, green Squad PR ends READY; «✅ خلص» only
when it is; a broken base never hides in an unrelated PR; a restart-killed build is started again for free."""
from __future__ import annotations

import asyncio
import os
import subprocess
import time
from datetime import datetime, timezone

import pytest

from v2 import base_break as bb
from v2.orchestration import final_no_wait as fnw
from v2.orchestration import final_ready as fr
from v2.orchestration import pr_ready_gate as prg
from v2.orchestration import ready_rules as rr
from v2.orchestration import success_gate as sg

URL = "https://github.com/Acme/app/pull/7"
URL2 = "https://github.com/Acme/api/pull/9"


@pytest.fixture(autouse=True)
def _flags(monkeypatch):
    pass


def _gate(rows, status="verified", positive=True):
    return {"status": status, "positive": positive, "prs": rows, "failing": [], "reasons": []}


def _row(url=URL, pid="proj_a", verdict="green", ci="none", sandbox="green"):
    return {"url": url, "project_id": pid, "verdict": verdict, "ci": ci, "sandbox": sandbox}


def _now_iso():
    return datetime.now(timezone.utc).isoformat()


# ── ready rules (PURE) ────────────────────────────────────────────────────
def test_journey_running_is_info_on_a_built_green_pr():
    an = {"success_gate": _gate([_row()]), "journey": {"status": "running", "at": _now_iso()}}
    assert prg.decide(an, pr_url=URL, project_id="proj_a")["ready"] is True
    assert prg.info_kinds(an, pr_url=URL, project_id="proj_a") == ["journey_running"]


def test_journey_running_still_holds_while_ci_pending(monkeypatch):
    an = {"success_gate": _gate([_row(verdict="pending", ci="pending")], status="awaiting_ci", positive=False),
          "journey": {"status": "running", "at": _now_iso()}}
    kinds = [r["kind"] for r in prg.reasons(an, pr_url=URL, project_id="proj_a")]
    assert "journey_running" in kinds and "awaiting_ci" in kinds


def test_fix_unproven_is_info_when_build_and_ci_green():
    an = {"success_gate": _gate([_row(ci="green", sandbox="green_build")]),
          "reproduce_verify": {"action": "unproven", "detail": "fix unproven"}}
    assert prg.decide(an, pr_url=URL, project_id="proj_a")["ready"] is True
    assert "fix_unproven" in prg.info_kinds(an, pr_url=URL, project_id="proj_a")


def test_hard_blockers_still_hold():
    an = {"success_gate": _gate([_row()], status="blocked", positive=False),
          "sg_blocker:journey_failed:spec": {"kind": "journey_failed", "detail": "1 of 2 failed"},
          "journey": {"status": "running", "at": _now_iso()}}
    kinds = [r["kind"] for r in prg.reasons(an, pr_url=URL, project_id="proj_a")]
    assert "journey_failed" in kinds and "journey_running" not in kinds


def test_red_build_still_holds_with_journey_running():
    an = {"success_gate": {**_gate([_row(verdict="red", sandbox="red")], status="ci_red", positive=False),
                           "failing": [{"url": URL, "checks": ["sandbox build"]}]},
          "journey": {"status": "running", "at": _now_iso()}}
    kinds = [r["kind"] for r in prg.reasons(an, pr_url=URL, project_id="proj_a")]
    assert "ci_red" in kinds and "journey_running" in kinds


def test_split_and_gate_blockers_pure():
    rows = [{"kind": "journey_running"}, {"kind": "needs_migration"}]
    holds, infos = rr.split(rows, row=_row())
    assert [r["kind"] for r in holds] == ["needs_migration"] and [r["kind"] for r in infos] == ["journey_running"]
    assert rr.split(rows, row=_row(ci="pending"))[1] == []
    blk = [{"kind": "repro_unproven"}, {"kind": "needs_migration"}]
    keep, info = rr.gate_blockers(blk, [_row(), _row(URL2, "proj_b", ci="green")])
    assert [b["kind"] for b in keep] == ["needs_migration"] and [b["kind"] for b in info] == ["repro_unproven"]
    assert rr.gate_blockers(blk, [_row(), _row(URL2, "proj_b", verdict="none", ci="none")])[1] == []


# ── success gate: tests could not run on a green build; repro unproven on green PRs ──
def test_evaluate_tests_unavailable_is_build_evidence_without_ci():
    v = sg.evaluate(prs=[{"url": URL, "project_id": "p"}], builds={"p": {"verdict": "tests_unavailable"}},
                    ci={URL: {"state": "none", "failing": [], "pending": [], "passed": []}}, blockers=[],
                    started_at=0, now=10_000)
    assert v["status"] == sg.VERIFIED and v["prs"][0]["verdict"] == "green"


def test_evaluate_tests_unavailable_waits_for_real_ci():
    v = sg.evaluate(prs=[{"url": URL, "project_id": "p"}], builds={"p": {"verdict": "tests_unavailable"}},
                    ci={URL: {"state": "pending", "failing": [], "pending": ["ci"], "passed": []}}, blockers=[],
                    started_at=0, now=10)
    assert v["status"] == sg.AWAITING_CI


def test_evaluate_repro_unproven_on_green_prs_is_info():
    v = sg.evaluate(prs=[{"url": URL, "project_id": "p"}], builds={"p": {"verdict": "green"}},
                    ci={URL: {"state": "none", "failing": [], "pending": [], "passed": []}},
                    blockers=[{"kind": "repro_unproven", "detail": "x"}], started_at=0, now=10_000)
    assert v["status"] == sg.VERIFIED and v["info"][0]["kind"] == "repro_unproven"
    v = sg.evaluate(prs=[{"url": URL, "project_id": "p"}], builds={"p": {"verdict": "red"}},
                    ci={URL: {"state": "none", "failing": [], "pending": [], "passed": []}},
                    blockers=[{"kind": "repro_unproven", "detail": "x"}], started_at=0, now=10_000)
    assert v["status"] == sg.CI_RED and "blocker:repro_unproven" in v["reasons"]


def test_info_comment_once_and_never_on_merged():
    posted: list = []

    class R:
        def __init__(self, j):
            self._j = j

        def json(self):
            return self._j

    class H:
        def __init__(self, merged=False, have=""):
            self.merged, self.have = merged, have

        def get(self, url, **_k):
            if "/pulls/" in url:
                return R({"merged": self.merged, "state": "closed" if self.merged else "open"})
            return R([{"body": self.have}])

        def post(self, url, **k):
            posted.append(k["json"]["body"])
            return R({})

    assert rr.info_comment(URL, ["journey_running"], lang="ar", http=H(), hdr={"a": "b"}) == 1
    assert "<!-- sq:hold-info:journey_running -->" in posted[0] and "جاريًا" in posted[0]
    assert rr.info_comment(URL, ["journey_running"], http=H(have=posted[0]), hdr={"a": "b"}) == 0
    assert rr.info_comment(URL, ["journey_running"], http=H(merged=True), hdr={"a": "b"}) == 0


# ── the owner's final: ✅ only when ready ────────────────────────────────
def test_working_message_has_no_done_and_names_every_pr():
    t = fr.working_message([URL, URL2], lang="ar", dialect="")
    assert "✅" not in t.splitlines()[0] and t.startswith("⏳") and "pull/7" in t and "pull/9" in t
    assert "✅ خلص" not in t
    assert fr.working_message([URL], lang="en").startswith("⏳ Squad is still finishing")
    assert fr.ready_line([URL], "ar").startswith("✅ خلص")
    assert fr.ready_line([URL], "ar", "msa").startswith("✅ اكتمل")


def _fetch_open(_u):
    async def f(u):
        return {"state": "none", "pr_state": "open", "merged": False}
    return f


def test_hold_final_only_when_not_ready():
    held = {"analysis": {"success_gate": _gate([_row(verdict="none", sandbox="")], status="unverified_no_ci",
                                               positive=False)}}
    ready = {"analysis": {"success_gate": _gate([_row()])}}
    out = asyncio.run(fr.hold_final("spec_x", [URL], lang="ar", dialect="", get_spec=lambda _s: held,
                                    fetch=_fetch_open(URL)))
    assert out and out["text"].startswith("⏳") and out["wait"]["prs"] == [URL]
    assert asyncio.run(fr.hold_final("spec_x", [URL], lang="ar", dialect="", get_spec=lambda _s: ready,
                                     fetch=_fetch_open(URL))) is None


def _fu(spec, *, pending, monkeypatch):
    sent: list = []
    saved: dict = {}

    async def send(*a, **_k):
        sent.append(a)

    async def fake_send(rec, msg, send_fn, **_k):
        sent.append(msg)
    monkeypatch.setattr(sg, "_send", fake_send)
    st = {"final_at": 1, "finalize_done_at": 1, "prs": [URL], fr.KEY: {"at": time.time(), "prs": [URL], "lang": "ar"}}
    res = asyncio.run(fr.followup("spec_x", spec, st, time.time(), pending=pending, send=send, session={},
                                  get_spec=lambda _s: spec, update_spec=lambda sid, analysis: saved.update(analysis),
                                  fetch=_fetch_open(URL)))
    return res, sent, saved


def test_followup_sends_done_once_ready(monkeypatch):
    spec = {"analysis": {"success_gate": {**_gate([_row()]), "phone": "+1"}}}
    res, sent, saved = _fu(spec, pending=True, monkeypatch=monkeypatch)
    assert res == "sent" and sent == [fr.ready_line([URL], "ar")]
    assert saved["final_nowait"][fr.KEY]["done"] == "ready"


def test_followup_waits_while_squad_still_works(monkeypatch):
    spec = {"analysis": {"success_gate": {**_gate([_row(verdict="none", sandbox="")], status="unverified_no_ci",
                                                  positive=False), "phone": "+1"}}}
    res, sent, _ = _fu(spec, pending=True, monkeypatch=monkeypatch)
    assert res == "pending" and sent == []


def test_followup_honest_line_when_nothing_runs_and_still_held(monkeypatch):
    spec = {"analysis": {"success_gate": {**_gate([_row(verdict="red", sandbox="red")], status="ci_red",
                                                  positive=False), "phone": "+1",
                                          "failing": [{"url": URL, "checks": ["sandbox build"]}]}}}
    res, sent, saved = _fu(spec, pending=False, monkeypatch=monkeypatch)
    assert res == "sent" and sent and "✅" not in sent[0] and sent[0].startswith("⚠️")
    assert saved["final_nowait"][fr.KEY]["done"] == "held"


def test_followup_quiet_gate_marks_done_without_sending(monkeypatch):
    spec = {"analysis": {"success_gate": {**_gate([_row()]), "phone": "+1", "quiet_until": time.time() + 600}}}
    res, sent, saved = _fu(spec, pending=False, monkeypatch=monkeypatch)
    assert sent == [] and saved["final_nowait"][fr.KEY]["done"] == "ready"


# ── a build killed by a restart does not use one of its two tries ────────────
def test_restart_killed_build_keeps_its_try():
    old = time.time() - 3600
    store = {"analysis": {"success_gate": {"prs": [{"url": URL, "project_id": "p"}]},
                          "final_nowait": {"builds": {"p": {"state": "running", "at": old, "beat": old, "tries": 1}}}}}

    def get_spec(_s):
        return store

    def update_spec(_sid, analysis):
        store["analysis"].update(analysis)

    async def prove(*_a, **_k):
        return {"verdict": "green"}

    async def regate(_s):
        return "awaiting_ci"

    async def after(_s):
        return ""
    asyncio.run(fnw.run_builds("spec_x", prove=prove, regate=regate, get_spec=get_spec, update_spec=update_spec,
                               after=after))
    b = store["analysis"]["final_nowait"]["builds"]["p"]
    assert b["tries"] == 1 and b["deaths"] == 1 and b["verdict"] == "green"


# ── base branch broken ───────────────────────────────────────────────────
def test_base_break_pure():
    assert bb.outside_files(["a.ts", "b.ts"], ["a.ts"]) == ["b.ts"]
    assert bb.route([], True, 1, True) == "same_pr"
    assert bb.route(["b.ts"], False, 1, False) == "same_pr"
    assert bb.route(["b.ts"], None, 1, False) == "same_pr"
    assert bb.route(["b.ts"], True, 2, True) == "same_pr_base"
    assert bb.route(["b.ts"], True, 50, True) == "base_fix_pr"
    assert bb.route(["b.ts"], True, 2, False) == "base_fix_pr"
    assert bb.fix_branch("ABCDEF0123456789").startswith("squad/base-fix-")
    assert bb.safe_push_target("squad/base-fix-abc", "review")
    assert not bb.safe_push_target("review", "review") and not bb.safe_push_target("squad/base-fix-", "x")
    assert bb.is_squad_change("acme-owner", "n@x", "Merge pull request #149", "squad/1795")
    assert bb.is_squad_change("Squad", "squadcode-ai@users.noreply.github.com", "feat: x")
    assert not bb.is_squad_change("Alex", "n@x", "fix typo", "feature/x")
    assert "review" in bb.note_text("https://github.com/A/b/pull/12", "review", "ar")


def _sh(cwd, *a):
    return subprocess.run(["git", *a], cwd=cwd, capture_output=True, text=True, check=True).stdout


def _repo(tmp_path):
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "review", str(origin)], check=True)
    ws = tmp_path / "ws"
    subprocess.run(["git", "clone", "-q", str(origin), str(ws)], check=True, capture_output=True)
    _sh(ws, "config", "user.email", "t@t"), _sh(ws, "config", "user.name", "t")
    _sh(ws, "checkout", "-q", "-b", "review")
    (ws / "runner.ts").write_text("const x = res.bannerConfig;\n")
    (ws / "page.ts").write_text("export const a = 1;\n")
    _sh(ws, "add", "-A"), _sh(ws, "commit", "-qm", "base"), _sh(ws, "push", "-q", "origin", "review")
    _sh(ws, "checkout", "-q", "-b", "squad/req")
    (ws / "page.ts").write_text("export const a = 2;\n")
    _sh(ws, "commit", "-qam", "request change")
    return ws


class _Res:
    def __init__(self, passed):
        self.passed = passed


def _run_routed(ws, *, base_red, squad, opener_url="https://github.com/Acme/app/pull/77"):
    bb._base_cache.clear()
    rec: dict = {}

    async def build(*_a, **_k):
        return _Res(not base_red)

    async def opener(*_a, **_k):
        return opener_url
    sha = asyncio.run(bb.commit_routed(str(ws), {"tenant_id": "t"}, "proj_a", "spec_x", "review", build=build,
                                       opener=opener, update_spec=lambda sid, analysis: rec.update(analysis),
                                       squad_check=lambda _f: squad))
    return sha, rec


def test_base_fix_goes_to_its_own_pr_and_request_pr_keeps_only_its_edits(tmp_path, monkeypatch):
    ws = _repo(tmp_path)
    monkeypatch.setattr("agent.ci.ratchet.detect_test_command", lambda *_a, **_k: {"build_cmd": "npm run build"})
    (ws / "runner.ts").write_text("const x = res.funnel?.bannerConfig;\n")   # self-heal fixed the BASE file
    sha, rec = _run_routed(ws, base_red=True, squad=False)
    assert rec["base_break:proj_a"]["mode"] == "base_fix_pr"
    assert rec["base_break:proj_a"]["fix_pr"].endswith("/77")
    assert (ws / "runner.ts").read_text() == "const x = res.bannerConfig;\n"   # not inside the request PR
    assert sha == ""


def test_trivial_base_break_from_an_earlier_squad_pr_is_fixed_in_the_same_pr(tmp_path, monkeypatch):
    ws = _repo(tmp_path)
    monkeypatch.setattr("agent.ci.ratchet.detect_test_command", lambda *_a, **_k: {"build_cmd": "npm run build"})
    (ws / "runner.ts").write_text("const x = res.funnel?.bannerConfig;\n")
    sha, rec = _run_routed(ws, base_red=True, squad=True)
    assert rec["base_break:proj_a"]["mode"] == "same_pr_base" and sha
    assert "runner.ts" in _sh(ws, "show", "--name-only", "--format=", "HEAD")


def test_base_builds_so_edits_belong_to_the_change(tmp_path, monkeypatch):
    ws = _repo(tmp_path)
    monkeypatch.setattr("agent.ci.ratchet.detect_test_command", lambda *_a, **_k: {"build_cmd": "npm run build"})
    (ws / "runner.ts").write_text("const x = res.funnel?.bannerConfig;\n")
    sha, rec = _run_routed(ws, base_red=False, squad=False)
    assert sha and rec == {}


def test_base_break_flag_off_commits_as_before(tmp_path, monkeypatch):
    ws = _repo(tmp_path)
    (ws / "runner.ts").write_text("const x = res.funnel?.bannerConfig;\n")
    sha, rec = _run_routed(ws, base_red=True, squad=False)
    assert sha and rec == {}


def test_own_files_only_commit_on_pr(tmp_path):
    ws = _repo(tmp_path)
    (ws / "page.ts").write_text("export const a = 3;\n")
    sha, rec = _run_routed(ws, base_red=True, squad=False)
    assert sha and rec == {} and os.path.exists(ws / "page.ts")
