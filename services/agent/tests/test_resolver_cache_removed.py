"""Regression for 2026-06-08 FAQ-spec resolver-cache poisoning.

What happened
=============
On spec_e9903b9b03f34526, the `planning` stage_model_config was
[Sonnet, DeepSeek, Kimi, Qwen]. All three milestone failures showed
ONLY `openai/deepseek-v4-pro` in the cost ledger — Sonnet never ran.

Root cause: the process-local `_litellm_working_models` cache had a
5-minute TTL. When a single transient `_provider_creds_present`
check returned False for the bedrock kind (IAM blip, network glitch),
the resolver skipped Sonnet, picked DeepSeek (p2), and *cached the
pick for 5 minutes*. The pipeline never went idle long enough for
the TTL to expire — so every planning/execution call for the next
hour+ went to DeepSeek. And `_get_litellm_fallback` walks FORWARD
from the cached pick, so the chain-walker had no way to recover.

Fix in claude_runner.py:
  Remove the resolver memo entirely. The DB chain has its own 60s
  cache inside v2.stage_models — that's the only memo in the path.
  Every call to `_get_litellm_model` re-evaluates priorities, so a
  transient credential blip recovers on the next call.

These tests pin that the cache is gone (the module-level dict no
longer exists, and the resolver doesn't write to one).
"""
from __future__ import annotations

import sys
import types
from contextlib import contextmanager
from unittest import mock


@contextmanager
def _patched_stage_models(chain):
    """Stub v2.stage_models.get_stage_models to return `chain`."""
    fake = types.ModuleType("v2.stage_models")
    fake.get_stage_models = lambda task_type: chain
    fake.list_all = lambda: []
    prev = sys.modules.get("v2.stage_models")
    sys.modules["v2.stage_models"] = fake
    try:
        yield
    finally:
        if prev is None:
            del sys.modules["v2.stage_models"]
        else:
            sys.modules["v2.stage_models"] = prev


def test_no_litellm_working_models_module_global():
    """The poisoning dict must not exist at all. Anything still
    importing it is a leftover from before the fix."""
    import claude_runner
    assert not hasattr(claude_runner, "_litellm_working_models"), (
        "_litellm_working_models still defined — must be removed entirely. "
        "Even with no writers, leaving it as a module-global invites a "
        "future commit to re-introduce the poisoning."
    )


def test_resolver_re_evaluates_on_every_call_after_creds_blip():
    """The fix: if priority-1 creds are absent on call N, the resolver
    picks priority-2; if creds come back on call N+1, the resolver
    picks priority-1 again. Pre-fix, call N's pick was cached for 5
    min and N+1 also returned priority-2."""
    import claude_runner
    chain = [
        ("us.anthropic.claude-sonnet-4-6", "bedrock_anthropic_classic"),
        ("deepseek-v4-pro", "deepseek_direct"),
    ]
    # Make Bedrock creds appear missing on first call, present on second
    creds_responses = iter([False, True, True, True])

    def _fake_creds(provider):
        if provider == "bedrock_anthropic_classic":
            return next(creds_responses)
        return True

    # squad-core: walking to priority 2 is opt-in (SQ_MODEL_FALLBACK=on).
    with _patched_stage_models(chain), \
         mock.patch.dict("os.environ", {"SQ_MODEL_FALLBACK": "on"}), \
         mock.patch.object(claude_runner, "_provider_creds_present", _fake_creds):
        m1, p1 = claude_runner._get_litellm_model("planning")
        m2, p2 = claude_runner._get_litellm_model("planning")

    assert m1 == "deepseek-v4-pro", f"expected DeepSeek on blip, got {m1!r}"
    assert p1 == "deepseek_direct"
    # Cache-free behavior: priority-1 comes back the moment creds return
    assert m2 == "us.anthropic.claude-sonnet-4-6", (
        f"expected Sonnet to recover on next call (no cache poisoning), "
        f"got {m2!r}. The 5-min cache MUST stay removed."
    )
    assert p2 == "bedrock_anthropic_classic"


def test_resolver_always_picks_priority_one_when_healthy():
    """Sanity: with everything healthy, every call gets priority 1.
    No cache means no surprise — just a fresh chain walk every time."""
    import claude_runner
    chain = [
        ("us.anthropic.claude-sonnet-4-6", "bedrock_anthropic_classic"),
        ("deepseek-v4-pro", "deepseek_direct"),
        ("kimi-k2.6", "moonshot_direct"),
    ]
    with _patched_stage_models(chain), \
         mock.patch.object(claude_runner, "_provider_creds_present", lambda p: True):
        for _ in range(5):
            m, p = claude_runner._get_litellm_model("planning")
            assert m == "us.anthropic.claude-sonnet-4-6"
            assert p == "bedrock_anthropic_classic"


def test_source_no_longer_contains_300_second_ttl():
    """Belt-and-braces: the cache constants must be gone from the
    EXECUTABLE BODY of `_get_litellm_model`. The docstring is allowed
    to reference them as part of the post-mortem. Source-level read
    is immune to sys.modules pollution per
    feedback_ruff_and_pytest_before_push."""
    import ast
    import inspect

    import claude_runner
    src = inspect.getsource(claude_runner._get_litellm_model)
    # Parse, drop the docstring, then check the rest.
    tree = ast.parse(src.lstrip())
    fn = tree.body[0]
    # Drop docstring (first stmt if it's an Expr with a Constant string)
    if (fn.body and isinstance(fn.body[0], ast.Expr)
            and isinstance(fn.body[0].value, ast.Constant)
            and isinstance(fn.body[0].value.value, str)):
        body = fn.body[1:]
    else:
        body = fn.body
    body_src = "\n".join(ast.unparse(node) for node in body)

    assert "_litellm_working_models" not in body_src, (
        "Found `_litellm_working_models` reference in the EXECUTABLE "
        "body of _get_litellm_model — the poisoning cache was "
        "reintroduced."
    )
    # The 300-second TTL constant was the marker of the old cache.
    # Stand-alone "300" in code (not in a comment, not in a docstring).
    assert " 300" not in body_src and "300 " not in body_src, (
        "Found '300' literal in _get_litellm_model body — looks like "
        "the 5-minute resolver cache was reintroduced."
    )
