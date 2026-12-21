"""W1 security — agent command-execution hardening (audit S1/S4, infra B-2/S-2).

Covers:
  * the allowlisted child env (workspace/child_env) against a fake os.environ
    full of the real production secret NAMES;
  * real subprocesses (safe_run / scrubbed_run / the v2 run_command tool) that
    run printenv and cat /proc/self/environ and must show none of them;
  * per-call git auth (credential helper from env, hooks off);
  * the builder client: Authorization header against the REAL builder app,
    returncode 0 preserved, failures raise instead of running locally, and the
    SQ_BUILDER_LOCAL_FALLBACK escape hatch;
  * the builder's /run env allowlist (no SQ_BUILDER_TOKEN in children);
  * PR_SET_DUMPABLE=0 hides a process's environ from a same-uid child;
  * a static guard: modules that run repo/agent-controlled commands must not
    spawn raw subprocesses with the inherited env.
No stdout/log assertions.
"""
from __future__ import annotations

import importlib.util
import os
import pathlib
import re
import subprocess
import sys
import time

import pytest

from workspace.child_env import (
    GIT_TOKEN_ENV,
    build_child_env,
    git_auth_env,
    scrubbed_run,
    secret_like_names,
)

AGENT_ROOT = pathlib.Path(__file__).resolve().parents[1]
REPO_ROOT = AGENT_ROOT.parents[1]

# Secret NAMES present in the prod agent/worker env (verified on prod).
PROD_SECRET_NAMES = [
    "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "DATABASE_URL",
    "STRIPE_SECRET_KEY", "STRIPE_WEBHOOK_SECRET", "GITHUB_APP_ID", "GITHUB_APP_CLIENT_ID",
    "GITHUB_APP_CLIENT_SECRET", "GITHUB_APP_WEBHOOK_SECRET", "GITHUB_APP_PRIVATE_KEY",
    "GOOGLE_CLIENT_SECRET", "SLACK_BOT_TOKEN", "SLACK_SIGNING_SECRET", "SLACK_APP_TOKEN",
    "SLACK_CLIENT_SECRET", "OPENAI_API_KEY", "DEEPSEEK_API_KEY", "MOONSHOT_API_KEY",
    "XAI_API_KEY", "ZHIPU_API_KEY", "GOOGLE_API_KEY", "BRAVE_API_KEY",
    "BEDROCK_MANTLE_API_KEY", "ANTHROPIC_API_KEY", "ADMIN_JWT_SECRET", "ADMIN_WEB_TOKEN",
    "INTERNAL_WA_SECRET", "SQ_BUILDER_TOKEN", "COOLIFY_API_TOKEN",
    "TYPESAFE_API_KEY", "REDIS_URL", "SENTRY_DSN", "GPG_KEY", "SESSION_SECRET",
    "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI", "AWS_CONTAINER_CREDENTIALS_FULL_URI",
    "AWS_CONTAINER_AUTHORIZATION_TOKEN", "ECS_CONTAINER_METADATA_URI",
    "ECS_CONTAINER_METADATA_URI_V4", "AWS_WEB_IDENTITY_TOKEN_FILE", "AWS_ROLE_ARN"
]
TOOLCHAIN = {
    "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": "/app", "LANG": "C.UTF-8",
    "CARGO_HOME": "/app/.cargo", "RUSTUP_HOME": "/app/.rustup", "GOPATH": "/app/go",
    "GOCACHE": "/app/.cache/go-build", "GRADLE_USER_HOME": "/app/.gradle",
    "MAVEN_USER_HOME": "/app/.m2", "NPM_CONFIG_CACHE": "/app/.npm",
    "NUGET_PACKAGES": "/app/.nuget", "DOTNET_CLI_HOME": "/app/.dotnet",
    "DOTNET_NOLOGO": "1", "PYTHONUNBUFFERED": "1",
}


def _secret_value(name: str) -> str:
    return f"w1fake-{name.lower()}-c4n4ry"


def _fake_prod_env() -> dict[str, str]:
    env = dict(TOOLCHAIN)
    env.update({n: _secret_value(n) for n in PROD_SECRET_NAMES})
    env["WORKSPACES_ROOT"] = "/workspaces"
    return env


@pytest.fixture
def prod_secrets_in_environ(monkeypatch):
    for n in PROD_SECRET_NAMES:
        monkeypatch.setenv(n, _secret_value(n))
    monkeypatch.delenv("SQ_CHILD_ENV_EXTRA_ALLOW", raising=False)
    return PROD_SECRET_NAMES


def _assert_no_canary(text: str) -> None:
    leaked = [n for n in PROD_SECRET_NAMES if _secret_value(n) in text]
    assert not leaked, f"secret values leaked into child: {leaked}"
    assert "c4n4ry" not in text


# ── 1. env builder ─────────────────────────────────────────────────────────

def test_child_env_drops_every_prod_secret_and_keeps_toolchain(monkeypatch):
    monkeypatch.delenv("SQ_CHILD_ENV_EXTRA_ALLOW", raising=False)
    env = build_child_env(base=_fake_prod_env())
    for n in PROD_SECRET_NAMES:
        assert n not in env, n
    assert secret_like_names(env) == []
    for k, v in TOOLCHAIN.items():
        assert env[k] == v, k
    assert env["AWS_EC2_METADATA_DISABLED"] == "true"
    assert not any(k.startswith(("AWS_CONTAINER", "ECS_")) for k in env)
    assert "c4n4ry" not in repr(env)


def test_child_env_is_never_a_copy_of_unknown_vars(monkeypatch):
    monkeypatch.delenv("SQ_CHILD_ENV_EXTRA_ALLOW", raising=False)
    env = build_child_env(base={"PATH": "/bin", "SOME_RANDOM_SERVICE_HOST": "db.internal"})
    assert "SOME_RANDOM_SERVICE_HOST" not in env


def test_operator_extra_allow_cannot_reopen_secrets():
    base = _fake_prod_env()
    base["MY_TOOL_HOME"] = "/opt/tool"
    base["SQ_CHILD_ENV_EXTRA_ALLOW"] = "MY_TOOL_HOME,STRIPE_SECRET_KEY,DATABASE_URL,AWS_ACCESS_KEY_ID"
    env = build_child_env(base=base)
    assert env["MY_TOOL_HOME"] == "/opt/tool"
    for n in ("STRIPE_SECRET_KEY", "DATABASE_URL", "AWS_ACCESS_KEY_ID"):
        assert n not in env


def test_secret_shaped_names_dropped_even_under_allowed_prefix():
    env = build_child_env(base={"PATH": "/bin", "DOTNET_NUGET_API_KEY": "x", "LC_SESSION_TOKEN": "y",
                                "DOTNET_ROOT": "/usr/share/dotnet"})
    assert "DOTNET_NUGET_API_KEY" not in env and "LC_SESSION_TOKEN" not in env
    assert env["DOTNET_ROOT"] == "/usr/share/dotnet"


def test_explicit_extra_is_the_only_secret_channel():
    env = build_child_env({GIT_TOKEN_ENV: "ghs_short", "DROP_ME": None}, base={"PATH": "/bin", "DROP_ME": "1"})
    assert env[GIT_TOKEN_ENV] == "ghs_short"
    assert "DROP_ME" not in env


# ── 2. real subprocesses ───────────────────────────────────────────────────

@pytest.mark.parametrize("cmd", ["printenv", "env", "cat /proc/self/environ | tr '\\0' '\\n'",
                                 "python3 -c 'import os; print(dict(os.environ))'"])
def test_safe_run_child_sees_no_secrets(prod_secrets_in_environ, tmp_path, cmd):
    from workspace.safe_subprocess import safe_run
    if "proc" in cmd and not os.path.exists("/proc/self/environ"):
        pytest.skip("no procfs")
    r = safe_run(cmd, shell=True, cwd=str(tmp_path), deadline_seconds=60)
    assert r.returncode == 0, r.stderr
    _assert_no_canary(r.stdout + r.stderr)
    for n in prod_secrets_in_environ:
        assert re.search(rf"(^|[\s'\"{{,]){n}=", r.stdout) is None or n == "AWS_EC2_METADATA_DISABLED"


def test_safe_run_explicit_env_still_reaches_child(prod_secrets_in_environ, tmp_path):
    from workspace.safe_subprocess import safe_run
    r = safe_run("printenv W1_EXPLICIT", shell=True, cwd=str(tmp_path),
                 env={"W1_EXPLICIT": "yes"}, deadline_seconds=30)
    assert r.stdout.strip() == "yes"


def test_scrubbed_run_child_sees_no_secrets(prod_secrets_in_environ, tmp_path):
    r = scrubbed_run(["sh", "-c", "printenv; cat /proc/self/environ 2>/dev/null"],
                     cwd=str(tmp_path), capture_output=True, text=True, timeout=30)
    assert r.returncode == 0
    _assert_no_canary(r.stdout)


def _v2_run_command_tool(monkeypatch, repo_path):
    import v2.tools.local_tools as lt

    class _Mgr:
        def ensure_repo(self, *_a, **_k):
            return repo_path

    monkeypatch.setattr(lt, "get_manager", lambda *a, **k: _Mgr())
    tools = lt.build_local_tools("proj-w1", {"app": "acme/app"}, github_token="unused")
    tool = next(t for t in tools if getattr(t, "name", "") == "run_command")
    return getattr(tool, "func", tool)


@pytest.mark.parametrize("cmd", ["printenv", "cat /proc/self/environ"])
def test_v2_run_command_tool_leaks_no_secrets(prod_secrets_in_environ, monkeypatch, tmp_path, cmd):
    monkeypatch.delenv("BUILDER_URL", raising=False)  # local path (dev / fallback)
    run_command = _v2_run_command_tool(monkeypatch, tmp_path)
    out = run_command(command=cmd, repo="", timeout=30)
    assert "Error" not in out[:20], out[:300]
    _assert_no_canary(out)


def test_claude_runner_bash_env_is_allowlisted(prod_secrets_in_environ):
    import claude_runner
    env = claude_runner._CLEAN_ENV
    assert secret_like_names({k: v for k, v in env.items()}) == []
    # module import may predate the fixture — verify against a fresh build too
    fresh = build_child_env({"HOME": "/app"})
    for n in PROD_SECRET_NAMES:
        assert n not in fresh


# ── 3. git auth per call ───────────────────────────────────────────────────

def _git_ok() -> bool:
    try:
        out = subprocess.run(["git", "--version"], capture_output=True, text=True, timeout=10).stdout
        major, minor = (int(x) for x in re.findall(r"(\d+)\.(\d+)", out)[0])
        return (major, minor) >= (2, 31)
    except Exception:  # noqa: BLE001
        return False


@pytest.mark.skipif(not _git_ok(), reason="git >= 2.31 required")
def test_git_auth_env_supplies_token_via_helper_and_disables_hooks(prod_secrets_in_environ, tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, timeout=30)
    env = build_child_env(git_auth_env("ghs_w1token"))
    fill = subprocess.run(["git", "credential", "fill"], cwd=tmp_path, env=env,
                          input="protocol=https\nhost=github.com\n\n",
                          capture_output=True, text=True, timeout=30)
    assert "password=ghs_w1token" in fill.stdout
    assert "username=x-access-token" in fill.stdout
    hp = subprocess.run(["git", "config", "core.hooksPath"], cwd=tmp_path, env=env,
                        capture_output=True, text=True, timeout=30)
    assert hp.stdout.strip() == "/dev/null"
    # nothing was persisted into the repo config
    cfg = (tmp_path / ".git" / "config").read_text()
    assert "ghs_w1token" not in cfg and "credential" not in cfg
    _assert_no_canary(repr(env))


# ── 4. builder client vs the REAL builder app ──────────────────────────────

BUILDER_TOKEN = "w1-builder-token-xyz"


def _load_runner(monkeypatch, workspaces: pathlib.Path, token: str = BUILDER_TOKEN):
    pytest.importorskip("fastapi")
    monkeypatch.setenv("WORKSPACES_ROOT", str(workspaces))
    monkeypatch.setenv("SQ_BUILDER_TOKEN", token)
    path = REPO_ROOT / "services" / "builder" / "runner.py"
    spec = importlib.util.spec_from_file_location("w1_builder_runner", path)
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, mod)  # pydantic resolves forward refs here
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def builder(monkeypatch, tmp_path):
    """Real services/builder/runner.py app behind builder_client's httpx calls."""
    from fastapi.testclient import TestClient

    import integrations.builder_client as bc

    ws = tmp_path / "workspaces"
    (ws / "proj").mkdir(parents=True)
    runner = _load_runner(monkeypatch, ws)
    seen: list[dict] = []
    with TestClient(runner.app) as client:
        def _post(url, json=None, headers=None, timeout=None):
            seen.append({"url": url, "headers": dict(headers or {})})
            return client.post(url.split("http://builder:8500", 1)[1], json=json, headers=headers or {})

        def _get(url, timeout=None):
            return client.get(url.split("http://builder:8500", 1)[1])

        monkeypatch.setattr(bc.httpx, "post", _post)
        monkeypatch.setattr(bc.httpx, "get", _get)
        monkeypatch.setenv("BUILDER_URL", "http://builder:8500")
        monkeypatch.setenv("SQ_BUILDER_LOCAL_FALLBACK", "false")
        monkeypatch.delenv("SQ_BUILDER_ALLOW_ROOT_RUN", raising=False)
        bc._health_cache.update(url=None, at=0.0, root=None)
        yield {"bc": bc, "runner": runner, "ws": ws, "cwd": str(ws / "proj"), "seen": seen}
        bc._health_cache.update(url=None, at=0.0, root=None)


def test_builder_client_sends_bearer_and_real_builder_accepts(builder):
    bc = builder["bc"]
    res = bc.run_sync("echo hello-from-builder", builder["cwd"], 30)
    assert builder["seen"][-1]["headers"]["Authorization"] == f"Bearer {BUILDER_TOKEN}"
    assert res.returncode == 0 and res.ok  # 0 must NOT be coerced to -1
    assert "hello-from-builder" in res.stdout


def test_builder_nonzero_exit_is_a_command_failure_not_unavailable(builder):
    res = builder["bc"].run_sync("exit 3", builder["cwd"], 30)
    assert res.returncode == 3 and not res.ok


def test_builder_wrong_token_raises_unauthorized(builder, monkeypatch):
    bc = builder["bc"]
    monkeypatch.setenv("SQ_BUILDER_TOKEN", "wrong")
    with pytest.raises(bc.BuilderUnavailable) as ei:
        bc.run_sync("echo x", builder["cwd"], 30)
    assert ei.value.reason == "unauthorized" and ei.value.status == 401


def test_builder_missing_token_raises_before_calling(builder, monkeypatch):
    bc = builder["bc"]
    monkeypatch.delenv("SQ_BUILDER_TOKEN", raising=False)
    with pytest.raises(bc.BuilderUnavailable) as ei:
        bc.run_sync("echo x", builder["cwd"], 30)
    assert ei.value.reason == "no_token"


def test_builder_run_child_env_has_no_builder_token_or_aws(builder, monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAW1FAKECANARY0000")
    res = builder["bc"].run_sync("printenv; cat /proc/self/environ", builder["cwd"], 30)
    assert res.returncode == 0
    assert BUILDER_TOKEN not in res.stdout
    assert "AKIAW1FAKECANARY0000" not in res.stdout
    assert "SQ_BUILDER_TOKEN" not in res.stdout


def test_builder_merge_env_allowlist(builder, monkeypatch):
    runner = builder["runner"]
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "s")
    env = runner._merge_env({"SQ_BUILDER_TOKEN": "x", "FOO": "bar", "PATH": "/evil"}, untrusted=True)
    assert "SQ_BUILDER_TOKEN" not in env and "AWS_SECRET_ACCESS_KEY" not in env
    assert env["FOO"] == "bar" and env["PATH"] != "/evil"
    assert env["AWS_EC2_METADATA_DISABLED"] == "true"
    trusted = runner._merge_env(None, untrusted=False)
    assert "SQ_BUILDER_TOKEN" not in trusted


def test_builder_healthz_reports_run_as_root_false_when_not_root(builder):
    if os.geteuid() == 0:
        pytest.skip("runs as root")
    assert builder["runner"].run_as_root() is False


def test_root_builder_is_refused(builder, monkeypatch):
    bc = builder["bc"]
    monkeypatch.setattr(builder["runner"], "run_as_root", lambda: True)
    with pytest.raises(bc.BuilderUnavailable) as ei:
        bc.run_sync("echo x", builder["cwd"], 30)
    assert ei.value.reason == "root_builder"
    bc._health_cache.update(url=None, at=0.0, root=None)
    monkeypatch.setenv("SQ_BUILDER_ALLOW_ROOT_RUN", "true")
    assert bc.run_sync("echo ok", builder["cwd"], 30).returncode == 0


# ── 5. builder failure → step fails, never runs locally (unless flag) ─────

@pytest.fixture
def dead_builder(monkeypatch, tmp_path):
    import integrations.builder_client as bc

    def _boom(*_a, **_k):
        raise ConnectionError("connection refused")

    ws = tmp_path / "workspaces"
    (ws / "proj").mkdir(parents=True)
    monkeypatch.setenv("WORKSPACES_ROOT", str(ws))
    monkeypatch.setenv("BUILDER_URL", "http://builder:8500")
    monkeypatch.setenv("SQ_BUILDER_TOKEN", BUILDER_TOKEN)
    monkeypatch.setenv("SQ_BUILDER_ALLOW_ROOT_RUN", "true")  # skip healthz probe
    monkeypatch.setenv("SQ_BUILDER_LOCAL_FALLBACK", "false")
    monkeypatch.setattr(bc.httpx, "post", _boom)
    return ws / "proj"


def test_run_routed_raises_when_builder_dead(dead_builder):
    import integrations.builder_client as bc
    with pytest.raises(bc.BuilderUnavailable) as ei:
        bc.run_routed("touch MARK", str(dead_builder), 30, caller="test")
    assert ei.value.reason == "unreachable"


def test_run_routed_fallback_flag_returns_none(dead_builder, monkeypatch):
    import integrations.builder_client as bc
    monkeypatch.setenv("SQ_BUILDER_LOCAL_FALLBACK", "true")
    assert bc.run_routed("touch MARK", str(dead_builder), 30, caller="test") is None


def test_ratchet_does_not_run_locally_when_builder_dead(dead_builder):
    from agent.ci.ratchet import run_local_test
    from integrations.builder_client import UNAVAILABLE_MARKER
    r = run_local_test(str(dead_builder), "touch MARK", timeout=30)
    assert r.passed is False
    assert UNAVAILABLE_MARKER in r.error_output
    assert not (dead_builder / "MARK").exists()


def test_ratchet_fallback_flag_reenables_local(dead_builder, monkeypatch):
    from agent.ci.ratchet import run_local_test
    monkeypatch.setenv("SQ_BUILDER_LOCAL_FALLBACK", "true")
    r = run_local_test(str(dead_builder), "touch MARK", timeout=30)
    assert r.passed is True
    assert (dead_builder / "MARK").exists()


def test_build_verifier_does_not_run_locally_when_builder_dead(dead_builder):
    import build_verifier
    ok, out = build_verifier._run_command("touch MARK", str(dead_builder), timeout=30)
    assert ok is False
    assert not (dead_builder / "MARK").exists()


def test_v2_run_command_does_not_run_locally_when_builder_dead(dead_builder, monkeypatch):
    run_command = _v2_run_command_tool(monkeypatch, dead_builder)
    out = run_command(command="npm --version > MARK", repo="", timeout=30)
    assert out.startswith("Error:")
    assert not (dead_builder / "MARK").exists()


def test_v2_run_command_fallback_flag_runs_locally(dead_builder, monkeypatch):
    monkeypatch.setenv("SQ_BUILDER_LOCAL_FALLBACK", "true")
    run_command = _v2_run_command_tool(monkeypatch, dead_builder)
    run_command(command="npm --version > MARK; true", repo="", timeout=30)
    assert (dead_builder / "MARK").exists()


def test_claude_runner_bash_does_not_run_locally_when_builder_dead(dead_builder):
    import claude_runner
    out = claude_runner._exec_tool("bash", {"command": "touch MARK"}, str(dead_builder), {})
    assert "builder sandbox unavailable" in str(out)
    assert not (dead_builder / "MARK").exists()


def test_preflight_classifies_unavailable_builder_as_setup_failure():
    from agent.ci.preflight import _detect_missing_tool
    from integrations.builder_client import BuilderUnavailable, unavailable_message
    msg = unavailable_message(BuilderUnavailable("down", reason="unreachable"))
    assert _detect_missing_tool(msg) == "builder-sandbox"


def test_per_todo_validate_skips_instead_of_local(dead_builder):
    import v2.per_todo_validate as ptv
    rc, _o, err, _t = ptv._run_via_builder("touch MARK", str(dead_builder), 30)
    assert rc == -1 and err.startswith("builder_unreachable")
    assert not (dead_builder / "MARK").exists()


def test_build_preview_sends_auth_header(monkeypatch):
    import asyncio

    import integrations.builder_client as bc
    seen = {}

    class _Resp:
        status_code = 200

        def json(self):
            return {"ok": True, "image_uri": "x:y", "returncode": 0, "duration_s": 1}

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, headers=None):
            seen["headers"] = headers
            return _Resp()

    monkeypatch.setenv("BUILDER_URL", "http://builder:8500")
    monkeypatch.setenv("SQ_BUILDER_TOKEN", BUILDER_TOKEN)
    monkeypatch.setattr(bc.httpx, "AsyncClient", _Client)
    res = asyncio.run(bc.build_preview(cwd="/workspaces/p", tag="t"))
    assert seen["headers"] == {"Authorization": f"Bearer {BUILDER_TOKEN}"}
    assert res.returncode == 0


# ── 6. /proc/<pid>/environ of the platform process ─────────────────────────

@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="linux procfs")
@pytest.mark.parametrize("mode", ["module", "pth"])
def test_nondumpable_hides_parent_environ_from_same_uid(tmp_path, mode):
    canary = "w1-nondumpable-c4n4ry"
    if mode == "module":
        code = ("import sys, time; sys.path.insert(0, %r); "
                "from security.process_hardening import make_nondumpable; "
                "assert make_nondumpable(); print('ready', flush=True); time.sleep(20)") % str(AGENT_ROOT)
    else:
        code = ("import site, time; site.addpackage(%r, 'sq_nondumpable.pth', set()); "
                "print('ready', flush=True); time.sleep(20)") % str(AGENT_ROOT / "security")
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "W1_CANARY": canary}
    proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, env=env, text=True)
    try:
        assert proc.stdout.readline().strip() == "ready"
        with pytest.raises(PermissionError):
            pathlib.Path(f"/proc/{proc.pid}/environ").read_bytes()
    finally:
        proc.kill()
        proc.wait(timeout=10)
    # control: without the hardening the same read succeeds (and leaks)
    ctl = subprocess.Popen([sys.executable, "-c", "import time; print('ready', flush=True); time.sleep(20)"],
                           stdout=subprocess.PIPE, env={**env, "SQ_PROCESS_NONDUMPABLE": "off"}, text=True)
    try:
        assert ctl.stdout.readline().strip() == "ready"
        assert canary.encode() in pathlib.Path(f"/proc/{ctl.pid}/environ").read_bytes()
    finally:
        ctl.kill()
        ctl.wait(timeout=10)


# ── 7. static guard: no raw inherited-env spawns in untrusted contexts ────

UNTRUSTED_SPAWN_MODULES = [
    "claude_runner.py", "build_verifier.py", "agent/ci/ratchet.py", "agent/ci/push_replayer.py",
    "agent/superpowers.py", "routers/indexing.py", "workspace/snapshot.py", "workspace/local_repo.py",
    "pr_lifecycle/evidence.py", "v2/migration_id_guard.py", "v2/behavioral_redgreen.py",
    "v2/graphify_discovery.py", "v2/workspace_pool.py", "v2/agents/diagnosis/agent.py",
    "v2/hunter/benchmark.py", "v2/hunter/runner.py", "v2/orchestration/spec_pipeline_v2.py",
    "v2/orchestration/honest_completion_gate.py", "v2/orchestration/preview_phases.py",
    "v2/preflight_spec.py", "v2/per_todo_validate.py", "v2/atlas_freshness.py",
    "v2/tools/local_tools.py", "agent/tools/local_tools.py", "v2/pipeline/verifier.py",
    "v2/pipeline/surgeon.py", "v2/pipeline/scout.py", "v2/pipeline/executor.py", "v2/hooks.py",
]
_RAW_SPAWN = re.compile(
    r"\b(?:subprocess\.(?:run|Popen|call|check_call|check_output)|os\.system|os\.popen|"
    r"asyncio\.create_subprocess_(?:exec|shell))\s*[(,]"
)


def test_untrusted_modules_have_no_raw_spawns():
    offenders = []
    for rel in UNTRUSTED_SPAWN_MODULES:
        for i, line in enumerate((AGENT_ROOT / rel).read_text().splitlines(), 1):
            if line.lstrip().startswith("#"):
                continue
            if _RAW_SPAWN.search(line):
                offenders.append(f"{rel}:{i}: {line.strip()[:100]}")
    assert not offenders, "use safe_run / workspace.child_env.scrubbed_*:\n" + "\n".join(offenders)


def test_safe_run_never_copies_os_environ():
    src = (AGENT_ROOT / "workspace" / "safe_subprocess.py").read_text()
    assert "dict(os.environ)" not in src and "os.environ.copy()" not in src
    assert "build_child_env(env)" in src


def test_fallback_default_is_off(monkeypatch):
    """W1 final: unset = builder-only; =true is the incident escape hatch."""
    from flags.registry import FLAGS
    from integrations import builder_client as bc
    monkeypatch.delenv("SQ_BUILDER_LOCAL_FALLBACK", raising=False)
    assert bc._FALLBACK_DEFAULT is False
    assert bc.local_fallback_enabled() is False
    assert FLAGS["SQ_BUILDER_LOCAL_FALLBACK"]["default"] is False
    for on in ("true", "1", "on", "yes", "TRUE"):
        monkeypatch.setenv("SQ_BUILDER_LOCAL_FALLBACK", on)
        assert bc.local_fallback_enabled() is True
    for off in ("false", "0", "off", "no"):
        monkeypatch.setenv("SQ_BUILDER_LOCAL_FALLBACK", off)
        assert bc.local_fallback_enabled() is False
