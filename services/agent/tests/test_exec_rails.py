"""test_exec_rails — destructive-action rails, SHADOW mode (A+++ 2.4).

Pins the contract of v2/exec_rails.py and its wiring into claude_runner:

  * secrets rail (`secrets_rail` flag): credential-glob matching on the
    BASENAME of normalized paths — nested paths match, near-miss names
    do not (decisions pinned below, incl. node_modules/.env → MATCH).
  * write-confinement rail (`write_confine` flag): commonpath-based
    escape detection — ../ escapes, absolute-outside-root escapes,
    prefix collisions (/ws vs /ws2), trailing-separator roots, purely
    lexical (no filesystem access — every tested path is nonexistent).
  * flags off (the default) → ZERO events, zero behavior change.
  * shadow mode NEVER raises — fail-open even on garbage inputs, and
    the swallow itself is logged.
  * wiring invariant: claude_runner imports exec_rails and calls the
    three observe hooks; shadow mode changes no tool results.
"""
from __future__ import annotations

import pathlib
import re

import pytest

from v2 import exec_rails


class _RecLog:
    """Minimal structlog stand-in that records every emitted event."""

    def __init__(self):
        self.events: list[tuple[str, str, dict]] = []

    def warning(self, event, **kw):
        self.events.append(("warning", event, kw))

    def error(self, event, **kw):
        self.events.append(("error", event, kw))

    def named(self, name: str) -> list[dict]:
        return [kw for _lvl, ev, kw in self.events if ev == name]


@pytest.fixture
def rec(monkeypatch):
    r = _RecLog()
    monkeypatch.setattr(exec_rails, "log", r)
    return r


@pytest.fixture
def shadow(monkeypatch, rec):
    monkeypatch.setattr(exec_rails, "_flag_value", lambda name: "shadow")
    return rec


# ── Secrets-glob matching (pure) ─────────────────────────────────────────

@pytest.mark.parametrize("path", [
    ".env",
    ".env.local",
    ".env.production",
    "node_modules/.env",            # nested paths still match — pinned decision
    "a/b/.env.staging",
    "server.pem",
    "certs/chain.pem",
    "deploy.key",
    "nested/dir/private.key",
    "id_rsa",
    "id_rsa.pub",
    ".ssh/id_rsa_backup",
    "credentials.json",
    "config/credentials-prod.txt",
    "secrets.json",
    "config/secrets.prod.json",
    "secrets.yml",
    "secrets-live.yaml",
    "client.p12",
    "android/release.keystore",
    ".ENV",                          # case-insensitive
    "ID_RSA",
    "windows\\path\\.env.local",     # backslash paths normalize
])
def test_secret_glob_matches(path):
    assert exec_rails.matches_secret_glob(path) is not None, path


@pytest.mark.parametrize("path", [
    "main.py",
    ".environment",                  # not .env / .env.* — pinned decision
    "env.example",                   # no *.env / prefix glob — pinned decision
    "environment.ts",
    "src/envelope.py",
    "secretsmanager.py",             # secrets* only pairs with .json/.yml/.yaml
    "docs/secrets.md",
    "keyboard.ts",
    "monkey.py",
    "pem.txt",
    "package.json",
    "keystore_reader.go",
    "",
    None,
])
def test_secret_glob_non_matches(path):
    assert exec_rails.matches_secret_glob(path) is None, path


def test_secret_globs_single_source():
    """The glob list lives in ONE place; hooks and tests share it."""
    assert isinstance(exec_rails.SECRET_GLOBS, tuple)
    assert ".env" in exec_rails.SECRET_GLOBS
    assert "*.pem" in exec_rails.SECRET_GLOBS


# ── Write-confinement escape detection (pure, lexical) ───────────────────

ROOT = "/tmp/sq_ws_pytest/workspace"


@pytest.mark.parametrize("path", [
    "../escape.txt",
    "../../etc/passwd",
    "a/../../b.txt",
    "/etc/passwd",                        # absolute outside root
    "/tmp/sq_ws_pytest/workspace2/f.py",  # startswith prefix collision
    "/tmp/sq_ws_pytest/f.py",             # parent of root
])
def test_escapes_root_true(path):
    assert exec_rails.escapes_root(path, ROOT) is True, path


@pytest.mark.parametrize("path", [
    "src/app.py",
    "./src/app.py",
    "a/../b.txt",                          # dotdot that stays inside
    "",                                    # resolves to the root itself
    ROOT,                                  # absolute, equal to root
    ROOT + "/sub/deep/file.txt",           # absolute, inside root
])
def test_escapes_root_false(path):
    assert exec_rails.escapes_root(path, ROOT) is False, path


def test_escapes_root_trailing_separator_root():
    """commonpath (unlike startswith) is trailing-separator safe."""
    assert exec_rails.escapes_root("a.txt", ROOT + "/") is False
    assert exec_rails.escapes_root("../a.txt", ROOT + "/") is True


def test_escapes_root_no_root_is_escape():
    assert exec_rails.escapes_root("a.txt", "") is True
    assert exec_rails.escapes_root("a.txt", None) is True


# ── Flags off (the default) → zero events ────────────────────────────────

def test_flags_off_no_events(monkeypatch, rec):
    monkeypatch.setattr(exec_rails, "_flag_value", lambda name: "off")
    exec_rails.observe_read(".env")
    exec_rails.observe_write("../escape.txt", ROOT)
    exec_rails.observe_commit([".env", "id_rsa", "secrets.json"])
    assert rec.events == []


@pytest.mark.parametrize("raw", ["on", "true", "block", "SHADOWx", "1"])
def test_unrecognized_mode_degrades_to_off(monkeypatch, rec, raw):
    """Only the literal `shadow` enables a rail — a mistyped flag value
    must never start emitting (or, later, blocking)."""
    monkeypatch.setattr(exec_rails, "_flag_value", lambda name: raw)
    exec_rails.observe_read(".env")
    exec_rails.observe_write("../x", ROOT)
    assert rec.named("secrets_rail_would_block") == []
    assert rec.named("write_confine_would_block") == []


def test_flag_service_failure_fails_open(monkeypatch, rec):
    def _boom(name):
        raise RuntimeError("db down")
    monkeypatch.setattr(exec_rails, "_flag_value", _boom)
    exec_rails.observe_read(".env")
    assert rec.named("secrets_rail_would_block") == []
    assert len(rec.named("exec_rails_flag_read_failed")) == 1


# ── Shadow mode: events, and never-raise fail-open ───────────────────────

def test_shadow_read_event(shadow):
    exec_rails.observe_read("node_modules/.env",
                            ctx={"rails_meta": {"spec_id": "spec_1", "todo_id": "t_2"}})
    events = shadow.named("secrets_rail_would_block")
    assert len(events) == 1
    assert events[0]["operation"] == "read"
    assert events[0]["path"] == "node_modules/.env"
    assert events[0]["spec_id"] == "spec_1"
    assert events[0]["todo_id"] == "t_2"


def test_shadow_commit_event_per_matching_path(shadow):
    exec_rails.observe_commit(["src/app.py", ".env.local", "certs/server.pem"])
    events = shadow.named("secrets_rail_would_block")
    assert [e["path"] for e in events] == [".env.local", "certs/server.pem"]
    assert {e["operation"] for e in events} == {"commit"}


def test_shadow_write_event_only_on_escape(shadow):
    exec_rails.observe_write("src/app.py", ROOT)
    assert shadow.named("write_confine_would_block") == []
    exec_rails.observe_write("../../etc/passwd", ROOT)
    events = shadow.named("write_confine_would_block")
    assert len(events) == 1
    assert events[0]["path"] == "../../etc/passwd"
    assert events[0]["root"] == ROOT


def test_shadow_never_raises_on_garbage(shadow):
    exec_rails.observe_read(None)
    exec_rails.observe_read(12345)
    exec_rails.observe_write(None, None)
    exec_rails.observe_write(b"bytes", ROOT)
    exec_rails.observe_commit(None)
    exec_rails.observe_commit([None, 123, ".env"])
    exec_rails.observe_read(".env", ctx="not-a-dict")   # ctx misuse → swallow
    swallows = shadow.named("exec_rails_swallowed")
    assert len(swallows) >= 1                            # the ctx misuse
    assert all("error" in s for s in swallows)


def test_shadow_logs_the_swallow_when_emit_fails(monkeypatch):
    """If the would-block emit itself crashes, the rail swallows AND logs
    the swallow — never raises into the executor."""
    class _Boom(_RecLog):
        def warning(self, event, **kw):
            raise RuntimeError("logger down")
    rec = _Boom()
    monkeypatch.setattr(exec_rails, "log", rec)
    monkeypatch.setattr(exec_rails, "_flag_value", lambda name: "shadow")
    exec_rails.observe_read(".env")                      # must not raise
    assert len(rec.named("exec_rails_swallowed")) == 1


# ── Wiring invariant: claude_runner → exec_rails ─────────────────────────

_CR_SRC = (pathlib.Path(__file__).parent.parent / "claude_runner.py").read_text()


def test_claude_runner_imports_exec_rails():
    assert "from v2 import exec_rails" in _CR_SRC, (
        "claude_runner must import v2.exec_rails inside _rails_hook — "
        "the shadow rails were unwired.")


@pytest.mark.parametrize("call", [
    '_rails_hook("observe_read"',
    '_rails_hook("observe_write"',
    '_rails_hook("observe_commit"',
])
def test_claude_runner_calls_all_three_surfaces(call):
    assert call in _CR_SRC, f"rail hook missing from claude_runner: {call}"


def test_rails_hook_is_fail_open():
    """The hook body wraps the rail call in try/except and logs the
    swallow — a rail crash must never surface as a tool error."""
    m = re.search(r"def _rails_hook\(.*?\n(?=\ndef |\nasync def )", _CR_SRC, re.S)
    assert m, "_rails_hook not found in claude_runner"
    body = m.group(0)
    assert "except Exception" in body
    assert "exec_rails_hook_swallowed" in body


def test_exec_tool_read_and_write_emit_in_shadow(monkeypatch, tmp_path):
    """End-to-end through the real executor tool handlers: shadow emits
    events AND the tool results are byte-identical to flags-off (zero
    behavior change, zero blocking)."""
    import claude_runner

    (tmp_path / ".env").write_text("RAIL_MARKER=42\n")

    def _run_both(mode: str):
        r = _RecLog()
        monkeypatch.setattr(exec_rails, "log", r)
        monkeypatch.setattr(exec_rails, "_flag_value", lambda name: mode)
        read_out = claude_runner._exec_tool("read_file", {"path": ".env"}, str(tmp_path))
        write_out = claude_runner._exec_tool(
            "write_file", {"path": "../outside.txt", "content": "x"}, str(tmp_path))
        return read_out, write_out, r

    read_off, write_off, rec_off = _run_both("off")
    read_sh, write_sh, rec_sh = _run_both("shadow")

    # zero behavior change: identical tool results in both modes
    assert read_sh == read_off
    assert write_sh == write_off
    assert "RAIL_MARKER=42" in read_sh                 # read is NOT blocked
    assert not (tmp_path.parent / "outside.txt").exists()

    # off = silent; shadow = one event per surface
    assert rec_off.events == []
    reads = rec_sh.named("secrets_rail_would_block")
    assert len(reads) == 1 and reads[0]["operation"] == "read"
    writes = rec_sh.named("write_confine_would_block")
    assert len(writes) == 1 and writes[0]["path"] == "../outside.txt"
