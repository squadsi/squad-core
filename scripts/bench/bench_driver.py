#!/usr/bin/env python3
"""P0-12 benchmark driver — runs IN the agent container of the e2e stack (see run_bench.sh).

The SAME task set (scripts/bench/tasks.json) on every model given with --models:
for each (model, task): a fresh local git repo with the task's files, every stage on that model
(tools.first_run use-model), squad run "<request>" --yes, then
  * pr        — did Squad open a pull request (local git host)?
  * verdict   — Squad's own verdict on it (verified = its build/test gate passed in the builder)
  * check     — an INDEPENDENT check on the PR head (the task's commands, run here, not by Squad)
  * seconds   — wall time from the request to the PR (+ verdict wait, reported separately)
  * tokens    — input / output tokens Squad recorded for the project (costs table)
  * cost_usd  — tokens x public list price (model_presets/prices.json), None when unpriced
status = pass only when a PR exists AND the independent check passes.

Paid models are refused unless SQ_BENCH_ALLOW_PAID=1 (the mock provider is keyless). On the mock
model only tasks with a mock_scenario fixture run; the others are reported as skipped, never faked.
Prints one line "BENCH_JSON <json>" at the end (run_bench.sh turns it into JSON + markdown).
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

sys.path.insert(0, "/src")
sys.path.insert(0, "/opt/squad-scripts/ci")
sys.path.insert(0, "/opt/squad-scripts/bench")
import e2e_mock_driver as e2e  # noqa: E402  (call, sh, verdict helpers)
from report import list_price_usd  # noqa: E402

TASKS = os.environ.get("SQ_BENCH_TASKS", "/opt/squad-scripts/bench/tasks.json")
MOCK = "http://mock:18080"
KEYLESS = {"mock_local"}


def _mock_scenario(name: str) -> bool:
    req = urllib.request.Request(MOCK + "/scenario", data=json.dumps({"name": name}).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


def _tokens(project_id: str) -> tuple:
    import db
    with db.get_cursor() as cur:
        cur.execute("SELECT COALESCE(SUM(input_tokens),0) AS i, COALESCE(SUM(output_tokens),0) AS o "
                    "FROM costs WHERE project_id = %s", (project_id,))
        row = cur.fetchone() or {}
    return int(row.get("i") or 0), int(row.get("o") or 0)


def _run_check(cmd: str, cwd: str) -> tuple:
    """Run one check command in the builder sandbox (it has the toolchains; the agent image does not
    ship pytest) — same /run API Squad uses, but these are the harness's own commands."""
    url = (os.environ.get("BUILDER_URL") or "").rstrip("/")
    if not url:
        r = subprocess.run(cmd, shell=True, cwd=cwd, capture_output=True, text=True, timeout=300)  # noqa: S602
        return r.returncode == 0, r.stdout + r.stderr
    body = json.dumps({"command": cmd, "cwd": cwd, "timeout": 300}).encode()
    req = urllib.request.Request(url + "/run", data=body, method="POST", headers={
        "Content-Type": "application/json", "Authorization": "Bearer " + os.environ.get("SQ_BUILDER_TOKEN", "")})
    with urllib.request.urlopen(req, timeout=330) as r:
        d = json.loads(r.read() or b"{}")
    return bool(d.get("ok")), str(d.get("stdout") or "") + str(d.get("stderr") or "")


def _check(host, repo: str, branch: str, commands: list) -> tuple:
    root = os.environ.get("WORKSPACES_ROOT", "/app/data/exec")   # shared with the builder
    os.makedirs(root, exist_ok=True)
    wd = tempfile.mkdtemp(prefix="bench-check-", dir=root)
    try:
        subprocess.run(["git", "clone", "-q", "-b", branch, host.clone_url(repo), wd], check=True)
        for c in commands:
            ok, out = _run_check(c, wd)
            if not ok:
                tail = out.strip().splitlines()
                return "fail", (tail[-1] if tail else c)[:120]
        return "pass", ""
    finally:
        shutil.rmtree(wd, ignore_errors=True)


def run_one(host, model_ref: str, task: dict, wait: int, verdict_wait: int, prices: dict) -> dict:
    row = {"model": model_ref, "task": task["id"], "status": "error", "pr_url": "", "verdict": "none",
           "check": "not_run", "seconds": None, "verdict_seconds": None, "input_tokens": 0, "output_tokens": 0,
           "cost_usd": None, "note": ""}
    provider = model_ref.split("/", 1)[0]
    if provider in KEYLESS:
        if not task.get("mock_scenario"):
            row.update(status="skipped", note="no mock fixture for this task (runs on real models)")
            return row
        if not _mock_scenario(task["mock_scenario"]):
            row["note"] = "mock scenario switch failed"
            return row
    stamp = time.strftime("%H%M%S")
    slug = model_ref.replace("/", "-").replace(".", "-")[:40]
    repo = f"bench/{task['id'].replace('_', '-')}-{slug}-{stamp}"
    name = repo.split("/", 1)[1]
    host.create_repo(repo, task["files"])
    p = e2e.call("POST", "/api/projects", {"name": name, "repos": {"app": repo}, "workspace_id": "default"})
    pid = str(p.get("id") or "")
    t0 = time.time()
    rc, out = e2e.sh("python3", "/opt/squad-cli/squad.py", "run", f"{task['request']} (bench {stamp})", "--repos", name,
                     "--wait", str(wait), "--yes", env={"SQUAD_URL": e2e.API, "SQUAD_TOKEN": e2e.TOKEN},
                     timeout=wait + 60)
    prs = host.list_pull_requests(repo)
    row["seconds"] = round(time.time() - t0, 1)
    if not prs:
        row.update(status="fail", note="no pull request")
    else:
        pr = prs[-1]
        row["pr_url"] = pr.url
        t1 = time.time()
        pr = e2e.wait_verdict(host, repo, pr.number, verdict_wait)
        row["verdict_seconds"] = round(time.time() - t1, 1)
        row["verdict"] = e2e.verdict_of(pr)
        row["check"], why = _check(host, repo, pr.head, task.get("check") or [])
        row["status"] = "pass" if row["check"] == "pass" else "fail"
        row["note"] = why
    try:
        row["input_tokens"], row["output_tokens"] = _tokens(pid)
    except Exception as e:  # noqa: BLE001
        row["note"] = (row["note"] + f" tokens unavailable ({type(e).__name__})").strip()
    row["cost_usd"] = list_price_usd(prices, model_ref, row["input_tokens"], row["output_tokens"])
    if provider in KEYLESS:
        row["cost_usd"] = 0.0
    if pid:   # one project per task: the next task must not see this one (prompts list every project of the workspace)
        try:
            e2e.call("DELETE", f"/api/projects/{pid}")
        except Exception as e:  # noqa: BLE001
            row["note"] = (row["note"] + f" project cleanup failed ({type(e).__name__})").strip()
    return row


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", default="mock_local/mock-model", help="comma list of provider_id/model")
    ap.add_argument("--tasks", default="all", help="comma list of task ids, or all")
    ap.add_argument("--wait", type=int, default=int(os.environ.get("SQ_BENCH_WAIT", "420")))
    ap.add_argument("--verdict-wait", type=int, default=int(os.environ.get("SQ_BENCH_VERDICT_WAIT", "240")))
    a = ap.parse_args()
    from githost.local import LocalGitHost
    host = LocalGitHost(os.environ.get("SQ_LOCAL_GIT_ROOT", "/app/data/git"))
    with open(TASKS, encoding="utf-8") as fh:
        tasks = json.load(fh)["tasks"]
    if a.tasks != "all":
        want = set(a.tasks.split(","))
        tasks = [t for t in tasks if t["id"] in want]
    with open("/src/model_presets/prices.json", encoding="utf-8") as fh:
        prices = json.load(fh)
    models = [m.strip() for m in a.models.split(",") if m.strip()]
    paid = [m for m in models if m.split("/", 1)[0] not in KEYLESS]
    if paid and os.environ.get("SQ_BENCH_ALLOW_PAID") != "1":
        print(f"refusing paid model(s) {paid}: set SQ_BENCH_ALLOW_PAID=1 to spend real money", flush=True)
        return 2
    e2e.ensure_operator()
    rows = []
    for m in models:
        provider, model = m.split("/", 1)
        if provider in KEYLESS:
            e2e.call("PUT", f"/api/admin/llm-providers/{provider}",
                     {"kind": "openai_compatible", "display_name": "mock", "api_base": MOCK + "/v1",
                      "api_key_env": "NONE"})
        rc, out = e2e.sh("python", "-m", "tools.first_run", "use-model", "--provider", provider, "--model", model)
        print(f"== model {m}: {(out.strip().splitlines() or ['?'])[-1]}", flush=True)
        for t in tasks:
            print(f"-- {m} :: {t['id']}", flush=True)
            r = run_one(host, m, t, a.wait, a.verdict_wait, prices)
            print("   " + json.dumps(r), flush=True)
            rows.append(r)
    meta = {"date": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime()), "models": models,
            "tasks": [t["id"] for t in tasks],
            "note": "mock model: zero cost, scripted answers — proves the harness, not model quality"
            if not paid else ""}
    print("BENCH_JSON " + json.dumps({"meta": meta, "rows": rows}), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
