"""P0 lean-executor guards (2026-07-16): ranged-read default + patch-only edits
for existing files. Proves OFF == legacy heavy behaviour and ON == lean, and
that an EXPLICIT range is always honoured regardless of mode.
"""
import os

import claude_runner as cr
import flags


def _mk(tmp_path, name, n_lines):
    p = tmp_path / name
    p.write_text("".join(f"line {i}\n" for i in range(1, n_lines + 1)))
    return str(p)


def test_read_default_is_whole_file_when_off(tmp_path, monkeypatch):
    monkeypatch.setattr(flags, "is_on", lambda key, **kw: False)
    _mk(tmp_path, "big.txt", 300)
    out = cr._exec_tool("read_file", {"path": "big.txt"}, str(tmp_path))
    assert "line 300" in out          # legacy: whole file returned
    assert "ranged read" not in out


def test_read_default_is_paged_when_on(tmp_path, monkeypatch):
    monkeypatch.setattr(flags, "is_on", lambda key, **kw: True)
    _mk(tmp_path, "big.txt", 300)
    out = cr._exec_tool("read_file", {"path": "big.txt"}, str(tmp_path))
    assert "line 250" in out          # lean window
    assert "line 251" not in out      # capped
    assert "ranged read" in out       # paging hint present
    assert "offset=251" in out


def test_explicit_range_always_honoured(tmp_path, monkeypatch):
    monkeypatch.setattr(flags, "is_on", lambda key, **kw: True)
    _mk(tmp_path, "big.txt", 300)
    out = cr._exec_tool("read_file", {"path": "big.txt", "offset": 1, "limit": 10}, str(tmp_path))
    assert "line 10" in out
    assert "line 11" not in out       # explicit limit respected under lean


def test_full_overwrite_blocked_on_existing_when_on(tmp_path, monkeypatch):
    monkeypatch.setattr(flags, "is_on", lambda key, **kw: True)
    path = _mk(tmp_path, "code.txt", 300)
    before = open(path).read()
    out = cr._exec_tool("write_file", {"path": "code.txt", "content": "x\n"}, str(tmp_path))
    assert "blocked" in out.lower()
    assert "old_str" in out
    assert open(path).read() == before  # file untouched


def test_full_overwrite_allowed_when_off(tmp_path, monkeypatch):
    monkeypatch.setattr(flags, "is_on", lambda key, **kw: False)
    _mk(tmp_path, "code.txt", 300)
    out = cr._exec_tool("write_file", {"path": "code.txt", "content": "replaced\n"}, str(tmp_path))
    assert "blocked" not in out.lower()
    assert open(str(tmp_path / "code.txt")).read() == "replaced\n"


def test_new_and_tiny_files_still_whole_written_when_on(tmp_path, monkeypatch):
    monkeypatch.setattr(flags, "is_on", lambda key, **kw: True)
    # brand-new file — no existing file to patch, whole-write allowed
    out = cr._exec_tool("write_file", {"path": "new.txt", "content": "hello\n"}, str(tmp_path))
    assert "blocked" not in out.lower()
    # tiny existing file (≤ threshold) — whole-write still fine
    _mk(tmp_path, "tiny.txt", 5)
    out2 = cr._exec_tool("write_file", {"path": "tiny.txt", "content": "a\nb\n"}, str(tmp_path))
    assert "blocked" not in out2.lower()


def test_targeted_edit_works_under_lean(tmp_path, monkeypatch):
    monkeypatch.setattr(flags, "is_on", lambda key, **kw: True)
    path = _mk(tmp_path, "code.txt", 300)
    out = cr._exec_tool(
        "write_file",
        {"path": "code.txt", "old_str": "line 5\n", "new_str": "LINE FIVE\n"},
        str(tmp_path),
    )
    assert "blocked" not in out.lower()
    assert "LINE FIVE" in open(path).read()
