"""tests for Squad fix #8 (test environment, 2026-11-16, Alex plan):
(a) agent/ci/ci_presence.py — CI counts only when it runs on the PR's BASE branch
    (Acme: workflows on main/master/develop, Squad PRs into newversion/review);
(b) integrations/build_memory.py — per-stack memory profile, OOM → one low-memory
    retry → "build could not run: memory" (preflight setup failure, gate blocker).

Workflow texts are the REAL Acme ones (acmev1 / acmeapp / v2 ci.yml,
sso build.yml, acmeAI deploy.yml at their default-branch heads, 2026-11-16)."""
from __future__ import annotations

import base64
import os
import time
from types import SimpleNamespace

import pytest

from agent.ci import ci_presence as cip
from agent.ci import selftest
from integrations import build_memory as bm
from v2.orchestration import pr_ready_gate as prg
from v2.orchestration import success_gate as sg


@pytest.fixture(autouse=True)
def _legacy_hold_wording(monkeypatch):
    """Pins the hold wording before pr-hold-no-chores (2026-11-22; the new wording: test_pr_quality_2026_11_22)."""


ACAD_CI = """name: .NET CI

on:
  pull_request:
    branches: [main, master, develop]
  push:
    branches: [main, master]

jobs:
  build:
    runs-on: ubuntu-latest
"""
SSO_CI = """name: Build
on:
  push:
    branches: [master]
  pull_request:
    branches: [master]
  workflow_dispatch:
jobs: {}
"""
AI_DEPLOY = """name: deploy
on:
  push:
    branches: [main]
  workflow_dispatch:
jobs: {}
"""
V117 = "https://github.com/Acme/acmev1/pull/117"


@pytest.fixture(autouse=True)
def _flags_on(monkeypatch):
    cip._CACHE.clear()


# ── (a) presence ─────────────────────────────────────────────────────────
@pytest.mark.parametrize("files,base,state", [
    ({"ci.yml": ACAD_CI}, "newversion", cip.NOT_ON_BASE),     # acmev1 / v2
    ({"ci.yml": ACAD_CI}, "review", cip.NOT_ON_BASE),         # acmeapp
    ({"ci.yml": ACAD_CI}, "develop", cip.RUNS),
    ({"build.yml": SSO_CI}, "master", cip.RUNS),              # sso: Squad PRs into master DO get CI
    ({"deploy.yml": AI_DEPLOY}, "main", cip.NOT_ON_BASE),     # acmeAI: a deploy, never a PR check
    ({}, "main", cip.NONE),                                   # funnelsback / landing
])
def test_acme_repos(files, base, state):
    p = cip.presence_from_texts(files, base)
    assert p["state"] == state and p["base"] == base


def _repo(tmp_path, text=ACAD_CI):
    d = tmp_path / ".github" / "workflows"
    d.mkdir(parents=True)
    (d / "ci.yml").write_text(text)
    return str(tmp_path)


def _fake_github(base="newversion", workflows=None, checks=None):
    wf = {"ci.yml": ACAD_CI} if workflows is None else workflows
    calls = []

    def http_get(url, headers):
        calls.append(url)
        if url.endswith("/pulls/117"):
            return {"head": {"sha": "abc"}, "base": {"ref": base}, "state": "open"}
        if "/check-runs" in url:
            return {"check_runs": checks or []}
        if url.endswith("/status"):
            return {"statuses": []}
        if "/contents/.github/workflows?ref=" in url:
            return [{"name": n, "url": "wf:" + n} for n in wf]
        if url.startswith("wf:"):
            return {"content": base64.b64encode(wf[url[3:]].encode()).decode()}
        raise AssertionError(url)
    return http_get, calls


def test_presence_fetch_never_raises_and_caches():
    def boom(url, headers):
        raise RuntimeError("down")
    assert cip.fetch_for_pr("o/r", "newversion", {}, boom) == {}
    http_get, calls = _fake_github()
    a = cip.fetch_for_pr("Acme/acmev1", "newversion", {}, http_get)
    n = len(calls)
    b = cip.fetch_for_pr("Acme/acmev1", "newversion", {}, http_get)
    assert a == b and len(calls) == n


# ── (b) builder memory ───────────────────────────────────────────────────
def test_oom_detection():
    assert bm.is_oom(137) and bm.is_oom(-9)
    assert bm.is_oom(1, 'Microsoft.CSharp.Core.targets(97,5): error MSB6006: "csc" exited with code 137.')
    assert bm.is_oom(134, "FATAL ERROR: Reached heap limit Allocation failed - JavaScript heap out of memory")
    assert bm.is_oom(1, "...\nKilled\n")
    assert not bm.is_oom(1, "error CS0103: The name 'x' does not exist")
    assert not bm.is_oom(0, "JavaScript heap out of memory")       # warnings in a green build
    assert not bm.is_oom(137, "", timed_out=True)                   # our timeout kill ≠ memory


def test_profiles_and_low_memory_variant(monkeypatch):
    assert bm.stack_of("cd sso && dotnet build SSO.csproj -v q") == "dotnet"
    assert bm.stack_of("npx ng build --configuration=production 2>&1 | tail -80") == "node"
    assert bm.stack_of("npm run build") == "node" and bm.stack_of("python -m pytest") == ""
    assert bm.profile_env("npm run build") == {"NODE_OPTIONS": "--max-old-space-size=3584"}
    assert bm.profile_env("NODE_OPTIONS=--max-old-space-size=8192 ng build") == {}
    assert bm.profile_env("dotnet build a.sln") == {}               # V1 peak 1.7 GiB fits the 5 GiB cap
    monkeypatch.setenv("SQ_BUILDER_MEM_CAP_MB", "8192")
    assert bm.node_heap_mb() == 6656
    cmd, env, label = bm.low_memory_variant("cd x && dotnet build acme.sln -v q 2>&1 | tail -30")
    assert cmd == "cd x && dotnet build -m:1 -p:UseSharedCompilation=false -nodeReuse:false acme.sln -v q 2>&1 | tail -30"
    assert env["DOTNET_gcServer"] == "0" and label
    cmd, env, _ = bm.low_memory_variant("npx ng build")
    assert cmd == "npx ng build" and env["NG_BUILD_MAX_WORKERS"] == "1" and "NODE_OPTIONS" in env
    assert bm.low_memory_variant("make all") == ("", {}, "")


def _res(rc=0, out="", err="", to=False):
    return SimpleNamespace(returncode=rc, stdout=out, stderr=err, timed_out=to,
                           ok=rc == 0 and not to)


def test_preflight_classifies_memory_as_setup_failure():
    from agent.ci.preflight import _detect_missing_tool
    from integrations.builder_client import setup_failure_text
    assert _detect_missing_tool("lots of output\n" + bm.oom_text("dotnet build", "x")) == "memory"
    assert _detect_missing_tool("error CS0103") == ""
    assert setup_failure_text("memory").startswith("Build could not run: memory")


def test_finalize_build_records_oom_and_keeps_the_pr():
    src = open(os.path.join(os.path.dirname(__file__), "..", "v2", "orchestration", "spec_pipeline_v2.py")).read()
    assert '_outcome = "oom" if _pf_setup_fail and getattr(_pf, "missing_tool", "") == "memory"' in src
    assert "base_branch=_base_branch_of(project, project_id)" in src
