"""P1 test-gate detection (shipped DARK). Pure filesystem, no DB/builder."""
from __future__ import annotations

import json
import os

from v2 import per_todo_test as G


def _w(p, name, content=""):
    fp = os.path.join(p, name)
    os.makedirs(os.path.dirname(fp), exist_ok=True) if os.path.dirname(name) else None
    with open(fp, "w", encoding="utf-8") as f:
        f.write(content)


def test_mode_off_by_default(monkeypatch):
    monkeypatch.delenv("SQ_TEST_GATE_MODE", raising=False)
    assert G.test_gate_mode() == "off"
    monkeypatch.setenv("SQ_TEST_GATE_MODE", "shadow")
    assert G.test_gate_mode() == "shadow"
    monkeypatch.setenv("SQ_TEST_GATE_MODE", "garbage")
    assert G.test_gate_mode() == "off"


def test_should_run_false_when_off(tmp_path, monkeypatch):
    monkeypatch.delenv("SQ_TEST_GATE_MODE", raising=False)
    _w(str(tmp_path), "go.mod", "module x")
    run, cmd = G.should_run(str(tmp_path))
    assert run is False  # off → never runs even with a detectable command


def test_node_real_test_script(tmp_path):
    p = str(tmp_path)
    _w(p, "package.json", json.dumps({"scripts": {"test": "jest"}}))
    os.makedirs(os.path.join(p, "node_modules"))
    c = G.detect_test_command(p)
    assert c.stack == "node" and "npm test" in c.command


def test_node_placeholder_script_skipped(tmp_path):
    p = str(tmp_path)
    _w(p, "package.json", json.dumps(
        {"scripts": {"test": 'echo "Error: no test specified" && exit 1'}}))
    os.makedirs(os.path.join(p, "node_modules"))
    c = G.detect_test_command(p)
    assert c.skip_reason == "no_test_script" and c.command == ""


def test_node_no_modules_skipped(tmp_path):
    p = str(tmp_path)
    _w(p, "package.json", json.dumps({"scripts": {"test": "jest"}}))
    c = G.detect_test_command(p)
    assert c.skip_reason == "no_node_modules"


def test_python_pytest(tmp_path):
    p = str(tmp_path)
    os.makedirs(os.path.join(p, "tests"))
    c = G.detect_test_command(p)
    assert c.stack == "python" and "pytest" in c.command


def test_go(tmp_path):
    _w(str(tmp_path), "go.mod", "module x")
    c = G.detect_test_command(str(tmp_path))
    assert c.stack == "go" and c.command == "go test ./..."


def test_unknown_stack_skips(tmp_path):
    c = G.detect_test_command(str(tmp_path))
    assert c.skip_reason == "unknown_stack" and c.command == ""


def test_should_run_true_when_shadow(tmp_path, monkeypatch):
    monkeypatch.setenv("SQ_TEST_GATE_MODE", "shadow")
    _w(str(tmp_path), "go.mod", "module x")
    run, cmd = G.should_run(str(tmp_path))
    assert run is True and cmd.command == "go test ./..."
