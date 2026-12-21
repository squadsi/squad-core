"""In-loop executor context compaction (2026-07-16): stub the oldest tool-result
bodies once the running context balloons, keep the most recent full, preserve
every message (tool_use/tool_result pairing intact). Flag-gated, default OFF.
"""
import claude_runner as cr
import flags


def _msgs(n_tools, content_chars):
    """1 system + n (assistant tool_use, tool result) pairs with big bodies."""
    m = [{"role": "system", "content": "sys"}]
    for i in range(n_tools):
        m.append({"role": "assistant", "content": "", "tool_calls": [{"id": f"t{i}"}]})
        m.append({"role": "tool", "tool_call_id": f"t{i}", "content": "X" * content_chars})
    return m


def test_off_is_noop_even_over_budget(monkeypatch):
    monkeypatch.setattr(flags, "is_on", lambda key, **kw: False)
    m = _msgs(20, 40_000)                       # ~200K tokens, way over trigger
    before = [x.get("content") for x in m]
    out = cr._compact_executor_messages(m)
    assert [x.get("content") for x in out] == before   # untouched


def test_on_under_budget_is_noop(monkeypatch):
    monkeypatch.setattr(flags, "is_on", lambda key, **kw: True)
    m = _msgs(2, 500)                           # tiny, under trigger
    out = cr._compact_executor_messages(m)
    assert cr._COMPACT_STUB not in [x.get("content") for x in out]


def test_on_over_budget_stubs_old_keeps_recent(monkeypatch):
    monkeypatch.setattr(flags, "is_on", lambda key, **kw: True)
    m = _msgs(20, 40_000)                       # over the 110K trigger
    n_before = len(m)
    out = cr._compact_executor_messages(m)
    # structure preserved — no messages dropped (pairing intact)
    assert len(out) == n_before
    tool_contents = [x["content"] for x in out if x.get("role") == "tool"]
    # the last KEEP_RECENT stay full, the older ones are stubbed
    kept = tool_contents[-cr._COMPACT_KEEP_RECENT_TOOL:]
    stubbed = tool_contents[:-cr._COMPACT_KEEP_RECENT_TOOL]
    assert all(c == cr._COMPACT_STUB for c in stubbed)
    assert all(len(c) == 40_000 for c in kept)
    # and it actually shrank the running context (stubbed the stale bodies)
    assert cr._estimate_message_tokens(out) < cr._estimate_message_tokens(_msgs(20, 40_000))


def test_idempotent(monkeypatch):
    monkeypatch.setattr(flags, "is_on", lambda key, **kw: True)
    m = _msgs(20, 40_000)
    once = [x["content"] for x in cr._compact_executor_messages(m)]
    twice = [x["content"] for x in cr._compact_executor_messages(m)]
    assert once == twice               # second pass changes nothing more


# ── ops-tunable trigger (2026-07-18) ──────────────────────────────────

def test_trigger_default_lowered_to_50k():
    assert cr._COMPACT_TRIGGER_TOKENS == 50_000    # engages on the median exec call


def test_trigger_reads_ops_override(monkeypatch):
    monkeypatch.setattr(flags, "get", lambda k, **kw: "80000")
    assert cr._executor_compaction_trigger() == 80_000


def test_trigger_clamped_floor_never_zero(monkeypatch):
    monkeypatch.setattr(flags, "get", lambda k, **kw: "0")
    assert cr._executor_compaction_trigger() == 20_000     # floor, never starves


def test_trigger_clamped_ceiling(monkeypatch):
    monkeypatch.setattr(flags, "get", lambda k, **kw: "9999999")
    assert cr._executor_compaction_trigger() == 200_000


def test_trigger_default_when_unset(monkeypatch):
    monkeypatch.setattr(flags, "get", lambda k, **kw: kw.get("default"))
    assert cr._executor_compaction_trigger() == 50_000


def test_trigger_never_raises(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("flags down")
    monkeypatch.setattr(flags, "get", boom)
    assert cr._executor_compaction_trigger() == cr._COMPACT_TRIGGER_TOKENS
