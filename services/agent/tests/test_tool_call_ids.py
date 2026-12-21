"""Tool-call id integrity before a strict openai_compatible call (2026-07-18).

Root: DeepSeek-v4-pro rejected a long multi-project discovery payload with
"messages[43]: missing field `id`" (Anthropic tolerates a missing id). The
sanitizer guarantees every assistant tool_call has an id and every tool message
references one, IN ORDER — so the strict provider accepts the payload.
"""
from v2.agents.discovery.tool_call_ids import ensure_tool_call_ids


def test_noop_when_ids_present():
    msgs = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "tool_calls": [{"id": "a1", "function": {"name": "read"}}]},
        {"role": "tool", "tool_call_id": "a1", "content": "..."},
    ]
    before = [dict(m) for m in msgs]
    ensure_tool_call_ids(msgs)
    assert msgs == before                              # unchanged


def test_assigns_missing_assistant_tool_call_id():
    msgs = [
        {"role": "assistant", "tool_calls": [{"function": {"name": "read"}}]},  # no id
        {"role": "tool", "content": "result"},                                  # no tool_call_id
    ]
    ensure_tool_call_ids(msgs)
    tc_id = msgs[0]["tool_calls"][0]["id"]
    assert tc_id                                       # got an id
    assert msgs[1]["tool_call_id"] == tc_id            # tool linked to it, in order


def test_pairs_multiple_tool_calls_in_order():
    msgs = [
        {"role": "assistant", "tool_calls": [
            {"function": {"name": "a"}}, {"function": {"name": "b"}}]},
        {"role": "tool", "content": "ra"},
        {"role": "tool", "content": "rb"},
    ]
    ensure_tool_call_ids(msgs)
    ids = [tc["id"] for tc in msgs[0]["tool_calls"]]
    assert ids[0] != ids[1]                            # distinct
    assert msgs[1]["tool_call_id"] == ids[0]           # first tool → first call
    assert msgs[2]["tool_call_id"] == ids[1]           # second tool → second call


def test_partial_missing_id_only():
    # assistant has ids, but one tool message lost its tool_call_id
    msgs = [
        {"role": "assistant", "tool_calls": [{"id": "x1", "function": {"name": "a"}}]},
        {"role": "tool", "content": "r"},              # missing tool_call_id
    ]
    ensure_tool_call_ids(msgs)
    assert msgs[1]["tool_call_id"] == "x1"


def test_orphan_tool_message_gets_synthetic_id():
    msgs = [{"role": "tool", "content": "orphan"}]     # no preceding assistant
    ensure_tool_call_ids(msgs)
    assert msgs[0]["tool_call_id"]                     # non-empty, never crashes


def test_never_raises_on_garbage():
    assert ensure_tool_call_ids(None) is None
    assert ensure_tool_call_ids("nope") == "nope"
    ensure_tool_call_ids([None, 3, {"role": "assistant"}])  # no crash


def test_idempotent():
    msgs = [
        {"role": "assistant", "tool_calls": [{"function": {"name": "a"}}]},
        {"role": "tool", "content": "r"},
    ]
    ensure_tool_call_ids(msgs)
    once = [dict(m) for m in msgs]
    ensure_tool_call_ids(msgs)                          # second pass
    assert msgs == once                                # stable
