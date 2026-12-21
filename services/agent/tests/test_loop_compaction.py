"""Shared in-loop compaction (2026-07-17) — used by discovery/spec_gen under the
`discovery_compaction` flag. Same technique as the executor compaction (#183):
stub the oldest tool-result bodies once context balloons, keep recent full,
preserve every message.
"""
from v2 import loop_compaction as lc


def _msgs(n_tools, content_chars):
    m = [{"role": "system", "content": "sys"}]
    for i in range(n_tools):
        m.append({"role": "assistant", "content": "", "tool_calls": [{"id": f"t{i}"}]})
        m.append({"role": "tool", "tool_call_id": f"t{i}", "content": "X" * content_chars})
    return m


def test_disabled_is_noop_even_over_budget():
    m = _msgs(20, 40_000)
    before = [x.get("content") for x in m]
    out = lc.compact_tool_messages(m, enabled=False)
    assert [x.get("content") for x in out] == before


def test_under_budget_is_noop():
    m = _msgs(2, 500)
    out = lc.compact_tool_messages(m, enabled=True)
    assert lc._STUB not in [x.get("content") for x in out]


def test_over_budget_stubs_old_keeps_recent():
    m = _msgs(20, 40_000)
    n = len(m)
    out = lc.compact_tool_messages(m, enabled=True)
    assert len(out) == n                          # structure preserved
    tool = [x["content"] for x in out if x.get("role") == "tool"]
    assert all(c == lc._STUB for c in tool[:-lc._KEEP_RECENT])   # old stubbed
    assert all(len(c) == 40_000 for c in tool[-lc._KEEP_RECENT:])  # recent full
    assert lc.estimate_tokens(out) < lc._TRIGGER_TOKENS           # cut below trigger


def test_idempotent():
    m = _msgs(20, 40_000)
    once = [x["content"] for x in lc.compact_tool_messages(m, enabled=True)]
    twice = [x["content"] for x in lc.compact_tool_messages(m, enabled=True)]
    assert once == twice


def test_never_raises_on_garbage():
    assert lc.compact_tool_messages(None, enabled=True) is None
    assert lc.compact_tool_messages([{"role": "tool"}], enabled=True)  # no content key
