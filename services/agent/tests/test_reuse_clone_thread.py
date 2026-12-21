"""test_reuse_clone_thread — 2026-09-12 (mid-run freeze, #1 customer-spec death).

Same class of bug as tests/test_exec_tool_thread.py, in a path that was missed:
run_claude_code's local-clone REUSE fast-path did shutil.copytree + a blocking
network `git fetch` (900s deadline) INLINE on the async event loop. A slow fetch
froze the loop → the milestone/worker heartbeat (async tasks) starved → the
consumer_watchdog saw a "wedge" → SIGHUP-restarted the consumer → the in-flight
spec was reaped to `failed` mid-run (the SISA 9-failure stall signature). The
fallback full-clone path was ALREADY async (asyncio.create_subprocess_exec); only
the reuse path blocked.

The fix moves the copy + git ops into a sync helper dispatched via
`await asyncio.to_thread(...)` so the loop keeps heartbeating. Pinned at the
source level via a file read (no heavy import → runs in any env, like the ratchet
tests).
"""
from __future__ import annotations

import os
import re

_SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                    "claude_runner.py")


def _source() -> str:
    with open(_SRC, encoding="utf-8") as f:
        return f.read()


def _reuse_block(src: str) -> str:
    """The reuse-clone sync helper body — the region that must run OFF the loop."""
    start = src.index("def _reuse_local_clone_sync():")
    end = src.index("asyncio.to_thread(_reuse_local_clone_sync)", start)
    return src[start:end]


def test_blocking_reuse_ops_dispatched_via_to_thread():
    src = _source()
    assert "await asyncio.to_thread(_reuse_local_clone_sync)" in src, (
        "the local-clone reuse path must run its blocking copy + git fetch via "
        "asyncio.to_thread — inline they freeze the event loop and the heartbeat "
        "starves (watchdog wedge → consumer restart → in-flight spec reaped)"
    )


def test_the_slow_ops_live_inside_the_offloaded_helper():
    block = _reuse_block(_source())
    assert "shutil.copytree(_local_path" in block, (
        "shutil.copytree must be inside the offloaded reuse helper"
    )
    assert re.search(r'"git",\s*"fetch",\s*"origin"', block), (
        "the network `git fetch` must be inside the offloaded reuse helper"
    )


def test_no_awaited_safe_run_on_the_loop():
    # safe_run is synchronous; awaiting it directly is both wrong and a sign a
    # blocking call was re-inlined on the loop. Guard against that regression.
    assert not re.search(r"await\s+safe_run\(", _source()), (
        "safe_run is synchronous — offload via asyncio.to_thread, never `await` it"
    )
