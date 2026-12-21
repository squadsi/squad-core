#!/usr/bin/env python3
"""Scripted end-to-end run inside the e2e stack (docker-compose.e2e.yml).

Runs IN the agent container (code at /src, CLI at /opt/squad-cli):
  1. a local git repo demo/api (githost.local, bare repo in /srv/git)
  2. the mock model as a keyless provider, every stage on it
  3. the first operator + a project for the repo
  4. `squad run "<task>" --repos demo-api --yes` (CLI channel, cards answered [Y])
  5. asserts: a pull request record exists (local branch + PR object), the
     outcome line (verified / unverified) reached the CLI, and which scenario
     fixtures fired. Prints a transcript; exit 0 = pass.

No network, no GitHub, no paid model.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

API = "http://localhost:8000"
TOKEN = os.environ.get("ADMIN_WEB_TOKEN", "")
TASK = os.environ.get("SQ_E2E_TASK", "Add a GET /health endpoint that returns {\"ok\": true} and add a test for it")
TASK += f" (ref e2e-{int(time.time())})"   # the same text twice in a row is de-duplicated by the engine
WAIT = int(os.environ.get("SQ_E2E_WAIT", "420"))
VERDICT_WAIT = int(os.environ.get("SQ_E2E_VERDICT_WAIT", "300"))   # Squad's build/test gate runs after the PR opens
REPO = "demo/api"

APP = '''from http.server import BaseHTTPRequestHandler, HTTPServer


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"hello")
            return
        self.send_response(404)
        self.end_headers()


if __name__ == "__main__":
    HTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
'''
TEST = '''import app


def test_handler_exists():
    assert app.Handler
'''


def say(msg: str) -> None:
    print(f"== {msg}", flush=True)


def call(method: str, path: str, body: dict | None = None) -> dict:
    req = urllib.request.Request(API + path, data=json.dumps(body).encode() if body is not None else None,
                                 method=method)
    req.add_header("X-Admin-Token", TOKEN)
    req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read() or b"{}")


def sh(*cmd: str, env: dict | None = None, timeout: int = 120) -> tuple[int, str]:
    r = subprocess.run(list(cmd), capture_output=True, text=True, timeout=timeout,
                       env={**os.environ, **(env or {})})
    return r.returncode, (r.stdout + r.stderr)


def verdict_of(pr) -> str:
    """Squad's verdict as the PR shows it: verified = out of draft and no "not verified" line."""
    return "verified" if (not pr.draft and "not verified" not in (pr.body or "").lower()) else "unverified"


STALE_LINES = ("no preflight verdict recorded", "Tests: NOT_RUN")


def verdict_block(body: str) -> list:
    """The Build / Tests lines of the PR body's Evidence section (what the reviewer reads as the verdict)."""
    part = body.split("## Evidence", 1)[1] if "## Evidence" in body else ""
    return [ln.strip() for ln in part.splitlines() if ln.strip().startswith(("**Build:**", "Tests:"))]


def wait_verdict(host, repo: str, number: int, timeout: int):
    """Poll the PR record until Squad marks it verified (its build/test gate passed) or timeout."""
    end = time.time() + max(0, timeout)
    while True:
        pr = next((p for p in host.list_pull_requests(repo) if p.number == number), None)
        if pr is None or verdict_of(pr) == "verified" or time.time() >= end:
            return pr
        time.sleep(5)


def chat_since(ts: float) -> list:
    try:
        return [m for m in call("GET", f"/api/chat/messages?since={ts}").get("messages") or []]
    except Exception:  # noqa: BLE001
        return []


def gate_evidence(pr_url: str) -> list:
    """Squad's own gate record for the spec that opened pr_url: [(key, value)] (sg_build:* + success_gate)."""
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute("SELECT analysis FROM specs WHERE analysis->'success_gate'->'prs' @> %s::jsonb "
                        "ORDER BY created_at DESC LIMIT 1", (json.dumps([{"url": pr_url}]),))
            row = cur.fetchone() or {}
        an = row.get("analysis") or {}
        out = [(k, v) for k, v in an.items() if k.startswith("sg_build:")]
        g = an.get("success_gate") or {}
        out.append(("success_gate", {"status": g.get("status"), "positive": g.get("positive"),
                                     "prs": [{k: p.get(k) for k in ("ci", "sandbox", "verdict")} for p in g.get("prs") or []]}))
        return out
    except Exception as e:  # noqa: BLE001
        return [("unavailable", type(e).__name__)]


def ensure_operator() -> None:
    rc, out = sh("python3", "/opt/squad-cli/squad.py", "admin", "create", "--email", "operator@example.com",
                 "--name", "Operator", env={"SQUAD_URL": API, "SQUAD_TOKEN": TOKEN})
    print(out.strip()[-300:])


def _check_head(host, pr) -> str:
    """Start the PR head's app.py and call GET /health (harness evidence, not Squad's gate)."""
    import socket
    import tempfile
    with tempfile.TemporaryDirectory() as wd:
        subprocess.run(["git", "clone", "-q", "-b", pr.head, host.clone_url(REPO), wd], check=True)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        code = ("import sys; sys.path.insert(0, %r); import app; from http.server import HTTPServer; "
                "HTTPServer(('127.0.0.1', %d), app.Handler).serve_forever()") % (wd, port)
        srv = subprocess.Popen([sys.executable, "-c", code])
        try:
            for _ in range(30):
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as r:
                        return f"GET /health -> {r.status} {r.read().decode()[:60]}"
                except urllib.error.HTTPError as e:
                    return f"GET /health -> {e.code}"
                except Exception:  # noqa: BLE001 — server still starting
                    time.sleep(0.2)
            return "server did not start"
        finally:
            srv.terminate()


def main() -> int:
    sys.path.insert(0, "/src")
    from githost.local import LocalGitHost

    host = LocalGitHost(os.environ.get("SQ_LOCAL_GIT_ROOT", "/app/data/git"))
    say(f"1. local git repo {REPO}")
    bare = host.create_repo(REPO, {"app.py": APP, "tests/test_app.py": TEST, "README.md": "# demo api\n",
                                   # a standard Python project marker: Squad's build gate detects it
                                   # (compileall build + pytest) and runs both in the builder
                                   "requirements.txt": "# no third-party dependencies\n"})
    print(f"bare repo: {bare}  default branch: {host.default_branch(REPO)}")

    say("2. mock model as a keyless provider; every stage on it")
    call("PUT", "/api/admin/llm-providers/mock_local",
         {"kind": "openai_compatible", "display_name": "mock", "api_base": "http://mock:18080/v1",
          "api_key_env": "NONE"})
    rc, out = sh("python", "-m", "tools.first_run", "use-model", "--provider", "mock_local", "--model", "mock-model")
    print(out.strip().splitlines()[-1] if out.strip() else f"use-model rc={rc}")

    say("3. operator + project")
    cli_env = {"SQUAD_URL": API, "SQUAD_TOKEN": TOKEN}
    ensure_operator()
    existing = []
    try:
        listed = call("GET", "/api/projects")
        rows = listed if isinstance(listed, list) else list((listed.get("projects") or listed).values())
        existing = [p for p in rows if isinstance(p, dict) and p.get("name") == "demo-api"]
    except Exception as e:  # noqa: BLE001
        print("project list unavailable:", type(e).__name__)
    if existing:
        print("project (existing):", existing[0].get("id"))
    else:
        p = call("POST", "/api/projects", {"name": "demo-api", "repos": {"api": REPO}, "workspace_id": "default"})
        print("project:", {k: p.get(k) for k in ("id", "name", "repos") if k in p} or p)

    prs_before = host.list_pull_requests(REPO)
    say(f"4. squad run {TASK!r} --repos demo-api --yes")
    t0 = time.time()
    rc, out = sh("python3", "/opt/squad-cli/squad.py", "run", TASK, "--repos", "demo-api", "--wait", str(WAIT),
                 "--yes", env=cli_env, timeout=WAIT + 60)
    print(out.rstrip())
    print(f"squad run exit {rc} after {time.time() - t0:.0f}s")

    say("5. assertions")
    before = {p.number for p in prs_before}
    prs = [p for p in host.list_pull_requests(REPO) if p.number not in before]
    for pr in prs:
        print(f"PR #{pr.number} {pr.url} head={pr.head} base={pr.base} state={pr.state} draft={pr.draft} "
              f"sha={pr.head_sha[:10]} title={pr.title[:80]!r}")
    try:
        with urllib.request.urlopen("http://mock:18080/scenario", timeout=10) as r:
            fired = json.loads(r.read())
        names = [f.get("name") for f in fired.get("fired") or []]
        print(f"scenario {fired.get('name')!r}: {len(names)} fixture answers: {', '.join(dict.fromkeys(names))}")
    except Exception as e:  # noqa: BLE001
        print("scenario log unavailable:", type(e).__name__)
    verdicts, stale = [], []
    for i, pr in enumerate(prs):
        t1 = time.time()
        print(f"waiting up to {VERDICT_WAIT}s for Squad's build/test gate (builder) on PR #{pr.number} ...", flush=True)
        pr = wait_verdict(host, REPO, pr.number, VERDICT_WAIT) or pr
        prs[i] = pr
        v = verdict_of(pr)
        verdicts.append(v)
        print(f"Squad's verdict on PR #{pr.number} after {time.time() - t1:.0f}s: "
              f"{'VERIFIED (ready for review: build + tests passed in the builder)' if v == 'verified' else 'UNVERIFIED (draft — no build/test gate passed)'}")
        print("PR header: " + ((pr.body or "").strip().splitlines() or [""])[0][:160])
        block = verdict_block(pr.body or "")
        for ln in block:
            print("PR verdict block: " + ln[:200])
        stale.append(any(s in "\n".join(block) for s in STALE_LINES))
        for k, val in gate_evidence(pr.url):
            print(f"gate evidence {k}: {json.dumps(val)[:300]}")
        for m in chat_since(t0):
            txt = (m.get("text") or "").strip()
            if txt and ("/pull/" in txt or "update" in txt.lower()):
                print("chat> " + " | ".join(txt.splitlines()[:3])[:240])
        diff = subprocess.run(["git", "--git-dir", str(host.repo_path(REPO)), "diff", "--stat", f"{pr.base}...{pr.head}"],
                              capture_output=True, text=True).stdout.strip()
        print("diff vs base:\n" + "\n".join("  " + x for x in diff.splitlines()))
        print("independent check of the PR head: " + _check_head(host, pr))
    ok_pr = bool(prs)
    ok_outcome = any(w in out.lower() for w in ("verified", "unverified", "pull request", "/pull/"))
    # a verified PR whose description still carries a pre-build verdict line is a stale PR body
    ok_verified = bool(verdicts) and all(v == "verified" for v in verdicts) and not any(stale)
    if any(stale):
        print("STALE PR description: the verdict block was not refreshed after the build")
    tests_in_pr = any("tests/" in subprocess.run(
        ["git", "--git-dir", str(host.repo_path(REPO)), "diff", "--name-only", f"{p.base}...{p.head}"],
        capture_output=True, text=True).stdout for p in prs)
    print(f"RESULT pr={'yes' if ok_pr else 'no'} outcome_line={'yes' if ok_outcome else 'no'} "
          f"verdict={'VERIFIED' if ok_verified else 'UNVERIFIED'} test_in_pr={'yes' if tests_in_pr else 'no'}")
    need_verified = os.environ.get("SQ_E2E_REQUIRE_VERIFIED", "1") == "1"
    return 0 if (ok_pr and ok_outcome and (ok_verified or not need_verified)) else 1


if __name__ == "__main__":
    raise SystemExit(main())
