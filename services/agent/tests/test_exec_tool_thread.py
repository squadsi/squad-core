"""test_exec_tool_thread — 2026-07-10 (fix-stall-guard-and-exec-thread).

claude_runner's tool-round loop used to call the fully-sync _exec_tool
INLINE on the event loop. Tool subprocesses legally block up to
900-1800s (bash / _quick_build_check / builder httpx), freezing the
ENTIRE loop for that long: the heartbeat task can't tick
(STRANDED_AFTER_S=600 < 1800 → a LIVE milestone looks stranded → peer
recovery re-fires it → double execution), the cancel watcher can't
poll, and every concurrent spec on the container stalls.

The fix routes the call through `await asyncio.to_thread(_exec_tool,
...)`. These tests pin:
  * the callsite dispatches via asyncio.to_thread and no raw
    synchronous `= _exec_tool(` call remains (source pin — same style
    as tests/test_no_hardcoded_max_tokens_regression.py),
  * _exec_tool run via to_thread executes OFF the loop thread with
    identical semantics: same result string AND its bctx mutations
    (edit counters / history) are visible back on the loop thread.
"""
from __future__ import annotations

import asyncio
import inspect
import re
import threading

import claude_runner
from claude_runner import _exec_tool


class TestCallsiteOffLoop:
    def test_tool_round_loop_uses_to_thread(self):
        src = inspect.getsource(claude_runner)
        assert re.search(r"await asyncio\.to_thread\(\s*_exec_tool,", src), (
            "tool-round loop must dispatch _exec_tool via "
            "asyncio.to_thread — a raw call freezes the event loop for "
            "up to 1800s per tool (heartbeat/cancel-watcher starvation)"
        )
        assert not re.search(r"=\s*_exec_tool\(", src), (
            "raw synchronous `= _exec_tool(...)` callsite found in "
            "claude_runner — it would block the event loop"
        )


class TestThreadedSemantics:
    def test_runs_off_loop_thread_with_same_semantics(self, tmp_path):
        """_exec_tool through asyncio.to_thread: executes on a worker
        thread, returns the same result, and its bctx mutations (made
        in the worker thread) are visible to the loop thread."""
        recorded = {}

        def _recording_exec(name, args, cwd, bctx):
            recorded["exec_thread"] = threading.current_thread()
            return _exec_tool(name, args, cwd, bctx)

        bctx = {
            "total_edits": 0,
            "edits_since_check": 0,
            "edit_history": [],
            "build_cmd": None,
        }

        async def _drive():
            recorded["loop_thread"] = threading.current_thread()
            return await asyncio.to_thread(
                _recording_exec,
                "write_file",
                {"path": "hello.txt", "content": "hi"},
                str(tmp_path),
                bctx,
            )

        result = asyncio.run(_drive())
        assert "hello.txt updated" in result
        assert recorded["exec_thread"] is not recorded["loop_thread"], (
            "_exec_tool must run OFF the event-loop thread"
        )
        # bctx closure mutations from the worker thread are visible.
        assert bctx["total_edits"] == 1
        assert bctx["edit_history"] and bctx["edit_history"][0]["path"] == "hello.txt"
        assert (tmp_path / "hello.txt").read_text() == "hi"

    def test_read_file_via_to_thread_matches_direct_call(self, tmp_path):
        (tmp_path / "a.txt").write_text("line1\nline2\n")
        args = {"path": "a.txt"}
        direct = _exec_tool("read_file", args, str(tmp_path), {})

        async def _drive():
            return await asyncio.to_thread(
                _exec_tool, "read_file", args, str(tmp_path), {},
            )

        assert asyncio.run(_drive()) == direct
