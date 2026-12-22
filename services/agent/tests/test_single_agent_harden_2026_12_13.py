"""Single-agent hardening (2026-12-13): dedicated Bedrock role + CLI in the builder
behind a loopback signing proxy - the CLI and its Bash tool never hold an AWS credential.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import importlib.util
import json
import os
import pathlib
import stat
import sys
import time
import types

import pytest

from v2.single_agent import cli

AGENT_ROOT = pathlib.Path(__file__).resolve().parents[1]
REPO_ROOT = AGENT_ROOT.parents[1]
BUILDER_DIR = REPO_ROOT / "services" / "builder"
TOKEN = "sa-harden-builder-token"
CREDS = {"AWS_ACCESS_KEY_ID": "ASIAROLEKEY0000000000", "AWS_SECRET_ACCESS_KEY": "role-secret-value-xyz",
         "AWS_SESSION_TOKEN": "role-session-token-abc", "AWS_REGION": "us-east-1"}


def _sa():
    spec = importlib.util.spec_from_file_location("sa_bedrock_t", BUILDER_DIR / "sa_bedrock.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


# -- agent: role assumption -------------------------------------------------------

class _FakeSess:
    def __init__(self):
        self.calls = []

    def client(self, name, region_name=None):
        sess = self

        class _Sts:
            def assume_role(self, **k):
                sess.calls.append((name, region_name, k))
                return {"Credentials": {"AccessKeyId": "ASIAX", "SecretAccessKey": "s", "SessionToken": "t"}}
        return _Sts()




def test_bedrock_env_never_uses_federation_or_default_chain():
    src = (AGENT_ROOT / "v2" / "single_agent" / "cli.py").read_text()
    assert "get_federation_token" not in src
    assert "boto3.session.Session()" not in src and "boto3.client(" not in src


def test_fresh_remints_old_creds(monkeypatch):
    calls = []
    monkeypatch.setattr(cli, "bedrock_env",
                        lambda region="": calls.append(region) or {**CREDS, "_minted_at": str(time.time())})
    new = {**CREDS, "_minted_at": str(time.time())}
    assert cli._fresh(new) is new and not calls
    old = {**CREDS, "_minted_at": str(time.time() - cli.REFRESH_AFTER_S - 5)}
    cli._fresh(old)
    assert calls == ["us-east-1"] and time.time() - float(old["_minted_at"]) < 5
    cli._fresh(dict(CREDS))            # no timestamp (tests / callers) -> untouched
    assert len(calls) == 1


def test_binary_means_builder_configured(monkeypatch):
    monkeypatch.delenv("BUILDER_URL", raising=False)
    assert cli.binary() == ""
    monkeypatch.setenv("BUILDER_URL", "http://builder:8500")
    assert cli.binary() == "claude"


# -- agent -> builder call ---------------------------------------------------------

import httpx as _httpx  # noqa: E402

_REAL_ASYNC_CLIENT = _httpx.AsyncClient


def _patch_httpx(monkeypatch, handler):
    import httpx
    real = _REAL_ASYNC_CLIENT

    def factory(*a, **k):
        k["transport"] = httpx.MockTransport(handler)
        return real(*a, **k)
    monkeypatch.setattr(httpx, "AsyncClient", factory)


def test_run_posts_to_builder_without_creds_in_cli_env(monkeypatch, tmp_path):
    import httpx
    monkeypatch.setenv("BUILDER_URL", "http://builder:8500")
    monkeypatch.setenv("SQ_BUILDER_TOKEN", TOKEN)
    seen = {}

    def handler(req):
        seen["url"] = str(req.url)
        seen["auth"] = req.headers.get("authorization")
        seen["body"] = json.loads(req.content)
        out = "\n".join([json.dumps({"type": "system", "session_id": "S9"}),
                         json.dumps({"type": "result", "subtype": "success", "session_id": "S9",
                                     "total_cost_usd": 0.12, "num_turns": 3, "result": "done"})])
        return httpx.Response(200, json={"ok": True, "returncode": 0, "stdout": out, "stderr": "",
                                         "timed_out": False, "bedrock_calls": 4, "bedrock_denied": 0})
    _patch_httpx(monkeypatch, handler)
    res = asyncio.run(cli.run(str(tmp_path), "do it", system="sys", size="S", creds=dict(CREDS),
                              config_dir=str(tmp_path / ".c")))
    assert res.ok and res.session_id == "S9" and res.cost_usd == 0.12
    b = seen["body"]
    assert seen["url"] == "http://builder:8500/agent-session" and seen["auth"] == f"Bearer {TOKEN}"
    assert b["argv"][0] == "claude" and "--dangerously-skip-permissions" in b["argv"]
    assert not [k for k in b["env"] if k.startswith("AWS_")]
    assert "role-secret-value-xyz" not in json.dumps(b["env"]) + json.dumps(b["argv"])
    assert b["bedrock"]["AWS_SECRET_ACCESS_KEY"] == "role-secret-value-xyz"
    assert set(b["models"]) == {cli.MODEL, cli.SMALL_MODEL}


def test_run_builder_timeout_and_unavailable(monkeypatch, tmp_path):
    import httpx
    monkeypatch.setenv("BUILDER_URL", "http://builder:8500")
    _patch_httpx(monkeypatch, lambda r: httpx.Response(200, json={"ok": False, "returncode": -1, "stdout": "",
                                                                   "stderr": "", "timed_out": True}))
    res = asyncio.run(cli.run(str(tmp_path), "p", system="s", creds=dict(CREDS), config_dir=str(tmp_path / "c")))
    assert not res.ok and res.error == "timeout"
    _patch_httpx(monkeypatch, lambda r: httpx.Response(503, text="claude CLI not installed in the builder"))
    with pytest.raises(cli.Unavailable):
        asyncio.run(cli.run(str(tmp_path), "p", system="s", creds=dict(CREDS), config_dir=str(tmp_path / "c")))
    monkeypatch.delenv("BUILDER_URL")
    with pytest.raises(cli.Unavailable):
        asyncio.run(cli.run(str(tmp_path), "p", system="s", creds=dict(CREDS), config_dir=str(tmp_path / "c")))


# -- builder: grant policy + SigV4 -----------------------------------------------

def test_grant_policy_loopback_models_paths_cap_expiry(monkeypatch):
    sa = _sa()
    gid = sa.open_grant(CREDS, region="us-east-1", models=(), ttl_s=600)
    ok = "model/global.anthropic.claude-sonnet-5-5/invoke-with-response-stream"
    assert sa.check(gid, ok, "10.0.0.5")[0] is None                    # agent/worker containers: no
    g, model, op = sa.check(gid, ok, "127.0.0.1")
    assert g is not None and model == "global.anthropic.claude-sonnet-5-5" and op == "invoke-with-response-stream"
    assert sa.check(gid, "model/global.anthropic.claude-haiku-5-5/invoke", "127.0.0.1")[0] is not None
    for bad in ("model/global.anthropic.claude-opus-5-5/invoke", "model/us.anthropic.claude-sonnet-5-5/invoke",
                "inference-profiles", "model/global.anthropic.claude-sonnet-5-5/converse",
                "model/global.anthropic.claude-sonnet-5-5/invoke/../../x"):
        assert sa.check(gid, bad, "127.0.0.1")[0] is None, bad
    assert sa.check("nope", ok, "127.0.0.1")[1] == "no grant"
    monkeypatch.setattr(sa, "MAX_CALLS", sa._GRANTS[gid].calls)
    assert sa.check(gid, ok, "127.0.0.1")[1] == "call cap"
    sa._GRANTS[gid].expires_at = time.time() - 1
    assert sa.check(gid, ok, "127.0.0.1")[1] == "no grant" and gid not in sa._GRANTS
    with pytest.raises(ValueError):
        sa.open_grant({**CREDS, "AWS_SESSION_TOKEN": ""}, region="us-east-1")
    with pytest.raises(ValueError):
        sa.open_grant(CREDS, region="us-east-1", models=("global.anthropic.claude-opus-5-5",))
    assert "role-secret" not in repr(sa._GRANTS.get(sa.open_grant(CREDS, region="us-east-1")))


def test_sigv4_matches_botocore(monkeypatch):
    pytest.importorskip("botocore")
    import botocore.auth as ba
    from botocore.awsrequest import AWSRequest
    from botocore.credentials import Credentials
    sa = _sa()
    now = dt.datetime(2026, 12, 13, 8, 0, 0, tzinfo=dt.timezone.utc)
    host = "bedrock-runtime.us-east-1.amazonaws.com"
    path = "/model/global.anthropic.claude-sonnet-5-5/invoke-with-response-stream"
    body = b'{"x": 1}'
    mine = sa.sign("POST", host, path, body, {"content-type": "application/json"}, access_key="AK",
                   secret_key="SK", session_token="TOK", region="us-east-1", now=now)
    req = AWSRequest(method="POST", url=f"https://{host}{path}", data=body,
                     headers={"content-type": "application/json"})
    if hasattr(ba, "get_current_datetime"):
        monkeypatch.setattr(ba, "get_current_datetime", lambda *a, **k: now.replace(tzinfo=None))
    else:   # older botocore
        class _FixedDT(dt.datetime):
            @classmethod
            def utcnow(cls):
                return now.replace(tzinfo=None)
        monkeypatch.setattr(ba, "datetime", types.SimpleNamespace(datetime=_FixedDT, timezone=dt.timezone))
    ba.SigV4Auth(Credentials("AK", "SK", "TOK"), "bedrock", "us-east-1").add_auth(req)
    theirs = req.headers["Authorization"]
    assert req.headers["X-Amz-Date"] == mine["x-amz-date"]
    assert mine["authorization"].split("Signature=")[1] == theirs.split("Signature=")[1], (mine["authorization"], theirs)


def test_caller_env_and_session_env_hold_no_credentials():
    sa = _sa()
    env = sa.caller_env({"AWS_SECRET_ACCESS_KEY": "x", "AWS_SESSION_TOKEN": "y",
                         "ANTHROPIC_BEDROCK_BASE_URL": "http://evil", "CLAUDE_CONFIG_DIR": "/w/.c"})
    assert env == {"CLAUDE_CONFIG_DIR": "/w/.c"}
    s = sa.session_env("GID", region="us-east-1", port=8500)
    assert s["ANTHROPIC_BEDROCK_BASE_URL"] == "http://127.0.0.1:8500/sa-bedrock/GID"
    assert s["CLAUDE_CODE_SKIP_BEDROCK_AUTH"] == "1"
    assert not {"AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"} & set(s)


# -- builder app: /agent-session + /sa-bedrock --------------------------------------

def _load_runner(monkeypatch, ws):
    pytest.importorskip("fastapi")
    monkeypatch.setenv("WORKSPACES_ROOT", str(ws))
    monkeypatch.setenv("SQ_BUILDER_TOKEN", TOKEN)
    spec = importlib.util.spec_from_file_location("sa_harden_builder_runner", BUILDER_DIR / "runner.py")
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, mod)
    spec.loader.exec_module(mod)
    return mod


def test_agent_session_child_env_has_no_credentials(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    ws = tmp_path / "ws"
    (ws / "single_agent" / "r1").mkdir(parents=True)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "claude"
    # fake CLI: dumps its own environment (what its Bash tool would inherit) + a result event
    fake.write_text("#!/usr/bin/env python3\nimport json, os\n"
                    "print(json.dumps({'type': 'env', 'env': dict(os.environ)}))\n"
                    "print(json.dumps({'type': 'result', 'subtype': 'success', 'session_id': 'S1', 'result': 'ok'}))\n")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "builder-own-secret")
    runner = _load_runner(monkeypatch, ws)
    body = {"argv": ["claude", "-p", "x"], "cwd": str(ws / "single_agent" / "r1"), "timeout": 60,
            "env": {"CLAUDE_CONFIG_DIR": "/c", "AWS_SECRET_ACCESS_KEY": "sneaky"}, "bedrock": CREDS}
    hdr = {"Authorization": f"Bearer {TOKEN}"}
    with TestClient(runner.app) as client:
        assert client.post("/agent-session", json=body).status_code == 401
        r = client.post("/agent-session", json=body, headers=hdr)
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["ok"]
        child = next(json.loads(line)["env"] for line in d["stdout"].splitlines() if '"type": "env"' in line)
        dump = json.dumps(child)
        for secret in ("role-secret-value-xyz", "role-session-token-abc", "ASIAROLEKEY", "builder-own-secret",
                       "sneaky", TOKEN):
            assert secret not in dump, secret
        assert child["ANTHROPIC_BEDROCK_BASE_URL"].startswith("http://127.0.0.1:")
        assert child["CLAUDE_CODE_SKIP_BEDROCK_AUTH"] == "1" and child["CLAUDE_CONFIG_DIR"] == "/c"
        gid = child["ANTHROPIC_BEDROCK_BASE_URL"].rsplit("/", 1)[1]
        assert gid not in runner._sa._GRANTS                       # grant closed with the session
        bad = dict(body, argv=["bash", "-c", "id"])
        assert client.post("/agent-session", json=bad, headers=hdr).status_code == 422
        # proxy: TestClient is not loopback -> forbidden even with a live grant
        live = runner._sa.open_grant(CREDS, region="us-east-1")
        p = client.post(f"/sa-bedrock/{live}/model/global.anthropic.claude-sonnet-5-5/invoke", content=b"{}")
        assert p.status_code == 403


def test_images_cli_only_in_builder():
    agent_df = (AGENT_ROOT / "Dockerfile").read_text()
    builder_df = (BUILDER_DIR / "Dockerfile").read_text()
    assert "@anthropic-ai/claude-code@" not in agent_df
    assert "@anthropic-ai/claude-code@$" + "{CLAUDE_CODE_VERSION}" in builder_df and "sa_bedrock.py" in builder_df


def test_builder_dockerignore_keeps_every_copy_source():
    """2026-12-13: the EB build failed because .dockerignore (deny-all + allowlist) dropped sa_bedrock.py."""
    import fnmatch
    import re as _re
    rules = [ln.strip() for ln in (BUILDER_DIR / ".dockerignore").read_text().splitlines()
             if ln.strip() and not ln.strip().startswith("#")]

    def included(name):
        keep = True
        for r in rules:
            neg = r.startswith("!")
            pat = r[1:] if neg else r
            if fnmatch.fnmatch(name, pat):
                keep = neg
        return keep
    srcs = []
    for m in _re.finditer(r"^COPY\s+(?:--\S+\s+)*(.+?)\s+\S+\s*$", (BUILDER_DIR / "Dockerfile").read_text(), _re.M):
        if "--from=" in m.group(0):        # copied out of another image (uv), not from the build context
            continue
        srcs += m.group(1).split()
    assert "sa_bedrock.py" in srcs and "runner.py" in srcs
    missing = [s for s in srcs if not included(s)]
    assert not missing, missing
