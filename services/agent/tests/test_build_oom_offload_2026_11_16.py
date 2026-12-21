"""OOM offload to AWS CodeBuild (owner approved 2026-11-16 15:29, fix #8 option B).

A build still out of memory after the builder's low-memory retry runs ONCE on the
squadcode-oom-offload CodeBuild project; exit code + head/tail of its log come back; the
card says «البناء احتاج ذاكرة أكبر فمشي على سيرفر بناء خارجي». CodeBuild unavailable or the
tenant's monthly minutes used → the honest "build could not run: memory" stays.
"""
from __future__ import annotations

import datetime as dt
import stat
import time
import zipfile
from types import SimpleNamespace

import pytest

from integrations import build_memory as bm
from integrations import build_offload as bo
from integrations import builder_client as bc
from v2.orchestration import result_card as rc
from v2.orchestration import success_gate as sg

AR_LINE = "البناء احتاج ذاكرة أكبر فمشي على سيرفر بناء خارجي."


@pytest.fixture(autouse=True)
def _iso(monkeypatch):
    monkeypatch.delenv(bo.CAP_FLAG, raising=False)
    monkeypatch.setattr(bo, "_rclient", False)          # in-process minutes ledger
    bo._mem_minutes.clear()
    bo._notes.clear()
    yield
    bo._mem_minutes.clear()
    bo._notes.clear()


def _oom_res():
    r = bc.BuilderRunResult(returncode=137, stdout="", stderr="JavaScript heap out of memory", timed_out=False)
    r.stderr += "\n" + bm.oom_text("npx ng build", "node heap 3584 MiB, 1 build worker")
    return r


def _runner(out, calls=None):
    def run(command, cwd, *, tenant_id, env=None):
        if calls is not None:
            calls.append((command, cwd, tenant_id, env))
        return dict(out)
    return run


def test_not_oom_or_flag_off_or_unconfigured_is_unchanged(monkeypatch):
    calls = []
    plain = bc.BuilderRunResult(returncode=1, stdout="", stderr="error TS2304", timed_out=False)
    assert bo.maybe_offload("npx ng build", "/w/a", plain, tenant_id="t1", runner=_runner({}, calls)) is plain
    oom = _oom_res()
    assert bo.maybe_offload("npx ng build", "/w/a", oom, tenant_id="t1", runner=_runner({}, calls)) is oom
    assert bo.maybe_offload("npx ng build", "/w/a", oom, tenant_id="t1", runner=_runner({}, calls)) is oom
    assert calls == [] and bo.pop_note("/w") is None












def test_hook_never_raises():
    def boom(*a, **k):
        raise RuntimeError("x")
    oom = _oom_res()
    assert bo.maybe_offload("npx ng build", "/w/f", oom, tenant_id="t1", runner=boom) is oom


def test_zip_excludes_git_deps_and_secrets(tmp_path):
    ws = tmp_path / "ws"
    for p, body in {"a.sln": "x", "src/Program.cs": "class P{}", ".env": "SECRET=1", ".env.example": "K=",
                    "app/package.json": "{}", "app/package-lock.json": "{}", "app/node_modules/m/i.js": "x",
                    ".git/config": "[remote] url=https://x-access-token:ghs_abc@github.com", "bin/Debug/a.dll": "x",
                    "certs/server.pem": "k", "app/.npmrc": "//npm:_authToken=1"}.items():
        f = ws / p
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(body)
    assert bo.node_install_dirs(str(ws)) == ["app"]
    script = bo.run_script("cd app && npx ng build --configuration=production", {"A": "1"},
                           bo.node_install_dirs(str(ws)), str(ws))
    dest = tmp_path / "s.zip"
    n, size, skipped = bo.zip_workspace(str(ws), script, str(dest))
    names = set(zipfile.ZipFile(dest).namelist())
    assert {"a.sln", "src/Program.cs", ".env.example", "app/package.json", ".sq-offload/run.sh"} <= names
    assert not any(x.startswith((".git/", "bin/", "app/node_modules/")) for x in names)
    assert ".env" not in names and "certs/server.pem" not in names and "app/.npmrc" not in names
    assert skipped == 3 and n == 5
    info = zipfile.ZipFile(dest).getinfo(".sq-offload/run.sh")
    assert (info.external_attr >> 16) & stat.S_IXUSR
    assert "npm ci" in script and "'cd app && npx ng build --configuration=production'" in script
    assert "--max-old-space-size=12288" in script and 'echo "SQ_OFFLOAD_RC=$rc"' in script
    assert "export A=1" in script
    assert "runtime-versions" in bo.buildspec() and "bash .sq-offload/run.sh" in bo.buildspec()


class _FakeAWS:
    def __init__(self, statuses, log, phases=None, fail_start=False):
        self.statuses, self.log, self.phases, self.fail_start = list(statuses), log, phases or [], fail_start
        self.calls = []

    # s3
    def put_object(self, **kw):
        self.calls.append(("put", kw["Bucket"], kw["Key"], kw["ServerSideEncryption"]))

    def delete_object(self, **kw):
        self.calls.append(("delete", kw["Key"]))

    # codebuild
    def start_build(self, **kw):
        self.calls.append(("start", kw))
        if self.fail_start:
            raise RuntimeError("AccountLimitExceededException")
        return {"build": {"id": "squadcode-oom-offload:42", "buildStatus": "IN_PROGRESS"}}

    def batch_get_builds(self, ids):
        st = self.statuses.pop(0)
        t = dt.datetime(2026, 11, 16, 16, 0, tzinfo=dt.timezone.utc)
        return {"builds": [{"id": ids[0], "buildStatus": st, "phases": self.phases,
                            "startTime": t, "endTime": t + dt.timedelta(seconds=250),
                            "logs": {"groupName": "/aws/codebuild/squadcode-oom-offload",
                                     "streamName": "build/42"}}]}

    def stop_build(self, id):
        self.calls.append(("stop", id))

    # logs
    def get_log_events(self, **kw):
        if kw.get("nextToken"):
            return {"events": [], "nextForwardToken": kw["nextToken"]}
        return {"events": [{"message": ln} for ln in self.log.splitlines()], "nextForwardToken": "f1"}


def test_run_on_codebuild_failures_are_unavailable(tmp_path):
    (tmp_path / "a.sln").write_text("x")
    aws = _FakeAWS([], "", fail_start=True)
    out = bo.run_on_codebuild("dotnet build", str(tmp_path), tenant_id="t", clients=(aws, aws, aws),
                              sleep=lambda s: None)
    assert out["ok"] is False and any(c[0] == "delete" for c in aws.calls)
    aws = _FakeAWS(["FAILED"], "", phases=[{"phaseType": "DOWNLOAD_SOURCE", "phaseStatus": "CLIENT_ERROR"}])
    out = bo.run_on_codebuild("dotnet build", str(tmp_path), tenant_id="t", clients=(aws, aws, aws),
                              sleep=lambda s: None)
    assert out["ok"] is False and "DOWNLOAD_SOURCE" in out["error"]
    aws = _FakeAWS(["FAILED"], "error CS1002\nSQ_OFFLOAD_RC=1", phases=[{"phaseType": "BUILD", "phaseStatus": "FAILED"}])
    out = bo.run_on_codebuild("dotnet build", str(tmp_path), tenant_id="t", clients=(aws, aws, aws),
                              sleep=lambda s: None)
    assert out["ok"] and out["returncode"] == 1                        # a real code error comes back




def test_card_and_gate_lines():
    now = time.time()
    prs = [{"url": "https://github.com/o/r/pull/1", "project_id": "p1"}]
    ci = {prs[0]["url"]: {"state": "none"}}
    v = sg.evaluate(prs=prs, builds={"p1": {"verdict": "green", "offload": "ran"}}, ci=ci, blockers=[],
                    started_at=now, now=now)
    assert v["prs"][0]["offload"] == "ran"
    assert AR_LINE in rc.warnings(v, lang="ar")
    assert "The build needed more memory, so it ran on an external build server." in rc.warnings(v, lang="en")
    v = sg.evaluate(prs=prs, builds={"p1": {"verdict": "oom", "offload": "cap", "offload_cap": 300}}, ci=ci,
                    blockers=[], started_at=now - 4000, now=now)
    assert v["status"] == sg.BLOCKED and "blocker:build_oom" in v["reasons"]
    w = rc.warnings(v, lang="en")
    assert any("used its 300 external build minutes for this month" in x for x in w)
    assert any("300 دقيقة" in x for x in rc.warnings(v, lang="ar"))
    v = sg.evaluate(prs=prs, builds={"p1": {"verdict": "green"}}, ci=ci, blockers=[], started_at=now, now=now)
    assert "offload" not in v["prs"][0] and AR_LINE not in rc.warnings(v, lang="ar")


def test_record_build_keeps_the_offload_status():
    saved = {}
    sg.record_build("spec_x", "p1", "green", update_spec=lambda sid, analysis: saved.update(analysis),
                    offload={"status": "ran", "minutes": 4})
    assert saved[f"{sg.BUILD_PREFIX}p1"]["offload"] == "ran"
    saved.clear()
    sg.record_build("spec_x", "p1", "green", update_spec=lambda sid, analysis: saved.update(analysis))
    assert "offload" not in saved[f"{sg.BUILD_PREFIX}p1"]




def test_pop_note_matches_sub_paths(tmp_path):
    bo._note(str(tmp_path / "ws" / "api"), "ran")
    assert bo.pop_note(str(tmp_path / "other")) is None
    assert bo.pop_note(str(tmp_path / "ws"))["status"] == "ran"
    assert bo.pop_note("") is None
    assert SimpleNamespace  # noqa: B018 — keep import used
