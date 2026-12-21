"""Regression for 2026-05-24 (LLM provider registry creds never threaded).

PR #18 (commits ec77c1e..70d11e8) added `llm_providers` + `llm_models`
tables with `api_base` and `api_key_env` columns. Every single one of
the ~20 `litellm.acompletion(...)` call sites in the codebase called
litellm WITHOUT passing api_key or api_base — relying on litellm's
stock env-var heuristic. For `openai/`-prefixed models, litellm reads
OPENAI_API_KEY (not DEEPSEEK_API_KEY).

Result: every DeepSeek-direct call has been failing
AuthenticationError silently. Previous specs only succeeded because
the chain walker fell back to bedrock_mantle (custom litellm provider
that does read BEDROCK_MANTLE_API_KEY correctly).

Founder report (during S-ZFBTGZ Acme spec stuck): "WTF ARE YOU
TALKING ABOUT !! THE KEY NEVER BEEN REMOVED !"

The key never went anywhere. The bug was that the registry's
`api_key_env` column was never actually USED at the call site.

Fix: `cost.litellm_hook._wrap_completion` already intercepts every
litellm call (for billing/cost-meter purposes). Adding credential
injection there patches all ~20 call sites with one change.

These tests pin:
1. openai/ models get api_key + api_base injected from the registry
2. Non-openai/ models (bedrock/, bedrock_mantle/, anthropic/) pass
   through untouched — they have their own auth paths
3. Caller-supplied api_key always wins (override allowed)
4. Cache works (no DB hit on repeated calls)
5. DB outage → fail-open (call goes through with no injection,
   never blocked)
"""
from __future__ import annotations

import sys
import time
import types

# ── Test fixtures ────────────────────────────────────────────────────


class _FakeCursor:
    def __init__(self, row: dict | None) -> None:
        self._row = row
        self.executed: list[tuple] = []

    def execute(self, sql, params=None):
        self.executed.append((sql, params))
        # Validate the query references stage_model_config (the real
        # source of model→provider_id mapping). llm_models doesn't
        # exist on prod. This catches a regression that would re-break
        # the 2026-05-24 incident where the initial fix queried a
        # fictional table.
        if "FROM stage_model_config" not in sql and "FROM llm_providers" not in sql:
            raise RuntimeError(
                f"creds lookup query must reference stage_model_config "
                f"(llm_models doesn't exist on prod). Got: {sql[:200]}"
            )

    def fetchone(self):
        return self._row

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False


def _install_fake_db(monkeypatch, row):
    """Patch db.get_cursor to return a fake cursor with the given row."""
    fake = types.SimpleNamespace(get_cursor=lambda: _FakeCursor(row))
    monkeypatch.setitem(sys.modules, "db", fake)


def _clear_cache():
    """The creds cache is module-level — clear between tests."""
    from cost import litellm_hook
    litellm_hook._CREDS_CACHE.clear()


# ── 1) openai_compatible: api_key + api_base injected ────────────────


def test_openai_compatible_credentials_injected(monkeypatch):
    """The exact S-ZFBTGZ scenario. Model = openai/deepseek-v4-pro.
    Registry: provider_id=deepseek_direct, api_key_env=DEEPSEEK_API_KEY,
    api_base=https://api.deepseek.com/v1. After the wrapper runs,
    api_key + api_base must be present in kwargs."""
    _clear_cache()
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-real-key-here")
    _install_fake_db(monkeypatch, {
        "api_base": "https://api.deepseek.com/v1",
        "api_key_env": "DEEPSEEK_API_KEY",
    })

    captured: dict = {}

    def _orig(*args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return None

    from cost.litellm_hook import _wrap_completion
    wrapped = _wrap_completion(_orig)
    wrapped(model="openai/deepseek-v4-pro", messages=[])

    assert captured["kwargs"]["api_key"] == "sk-real-key-here"
    assert captured["kwargs"]["api_base"] == "https://api.deepseek.com/v1"
    assert captured["kwargs"]["model"] == "openai/deepseek-v4-pro"


def test_openai_compatible_via_positional_arg(monkeypatch):
    """Some call sites pass model positionally (litellm.completion(model_str, ...)).
    The wrapper must still detect and inject."""
    _clear_cache()
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-positional")
    _install_fake_db(monkeypatch, {
        "api_base": "https://api.deepseek.com/v1",
        "api_key_env": "DEEPSEEK_API_KEY",
    })

    captured: dict = {}

    def _orig(*args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs

    from cost.litellm_hook import _wrap_completion
    wrapped = _wrap_completion(_orig)
    wrapped("openai/deepseek-v4-pro", messages=[])

    assert captured["kwargs"]["api_key"] == "sk-positional"


# ── 2) Non-openai prefixes are untouched ─────────────────────────────


def test_bedrock_model_not_touched(monkeypatch):
    """Bedrock uses IAM auth via boto3, NOT api_key. The wrapper must
    NOT inject anything for bedrock/ models."""
    _clear_cache()
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-should-not-leak")
    # The fake DB would return DeepSeek-shaped row if called, so if
    # this test fails (i.e. injection fires for bedrock/), api_key
    # would be set — which would be wrong.
    _install_fake_db(monkeypatch, {
        "api_base": "https://api.deepseek.com/v1",
        "api_key_env": "DEEPSEEK_API_KEY",
    })

    captured: dict = {}

    def _orig(*args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs

    from cost.litellm_hook import _wrap_completion
    wrapped = _wrap_completion(_orig)
    wrapped(model="bedrock/us.anthropic.claude-sonnet-4-6", messages=[])

    assert "api_key" not in captured["kwargs"], (
        "bedrock/ models must NOT have api_key injected — uses IAM"
    )
    assert "api_base" not in captured["kwargs"]


def test_bedrock_mantle_model_not_touched(monkeypatch):
    """Bedrock-Mantle has its own custom litellm provider (per memory
    feedback_bedrock_mantle_for_open_models). It reads
    BEDROCK_MANTLE_API_KEY via its own provider config. Don't inject."""
    _clear_cache()
    _install_fake_db(monkeypatch, {
        "api_base": "https://api.deepseek.com/v1",
        "api_key_env": "DEEPSEEK_API_KEY",
    })

    captured: dict = {}

    def _orig(*args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs

    from cost.litellm_hook import _wrap_completion
    wrapped = _wrap_completion(_orig)
    wrapped(model="bedrock_mantle/zai.glm-5", messages=[])

    assert "api_key" not in captured["kwargs"]
    assert "api_base" not in captured["kwargs"]


def test_anthropic_direct_model_not_touched(monkeypatch):
    """anthropic/ prefix uses litellm's native Anthropic client which
    reads ANTHROPIC_API_KEY. Not openai-compatible — don't inject."""
    _clear_cache()
    _install_fake_db(monkeypatch, None)

    captured: dict = {}

    def _orig(*args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs

    from cost.litellm_hook import _wrap_completion
    wrapped = _wrap_completion(_orig)
    wrapped(model="anthropic/claude-sonnet-4-6", messages=[])

    assert "api_key" not in captured["kwargs"]


# ── 3) Caller override always wins ───────────────────────────────────


def test_caller_supplied_api_key_wins(monkeypatch):
    """If the caller passes api_key explicitly (e.g. tests, or a
    one-off probe script), don't overwrite it."""
    _clear_cache()
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-from-env")
    _install_fake_db(monkeypatch, {
        "api_base": "https://api.deepseek.com/v1",
        "api_key_env": "DEEPSEEK_API_KEY",
    })

    captured: dict = {}

    def _orig(*args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs

    from cost.litellm_hook import _wrap_completion
    wrapped = _wrap_completion(_orig)
    wrapped(
        model="openai/deepseek-v4-pro",
        api_key="sk-caller-override",
        messages=[],
    )

    assert captured["kwargs"]["api_key"] == "sk-caller-override", (
        "caller-supplied api_key must win — even if the DB has a value"
    )


def test_caller_supplied_api_base_wins(monkeypatch):
    """Same for api_base."""
    _clear_cache()
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-from-env")
    _install_fake_db(monkeypatch, {
        "api_base": "https://api.deepseek.com/v1",
        "api_key_env": "DEEPSEEK_API_KEY",
    })

    captured: dict = {}

    def _orig(*args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs

    from cost.litellm_hook import _wrap_completion
    wrapped = _wrap_completion(_orig)
    wrapped(
        model="openai/deepseek-v4-pro",
        api_base="https://staging.deepseek.test/v1",
        messages=[],
    )
    # api_key WAS injected (caller didn't override), api_base WAS NOT
    assert captured["kwargs"]["api_base"] == "https://staging.deepseek.test/v1"
    assert captured["kwargs"]["api_key"] == "sk-from-env"


# ── 4) Cache works ───────────────────────────────────────────────────


def test_creds_cache_avoids_db_on_repeat_calls(monkeypatch):
    """Once we resolve a model's creds, subsequent calls within
    _CREDS_TTL must NOT hit the DB. Saves a query on every LLM call."""
    _clear_cache()
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-cached")

    db_hits = [0]

    class _CountingCur:
        def execute(self, *_a, **_kw):
            db_hits[0] += 1

        def fetchone(self):
            return {
                "api_base": "https://api.deepseek.com/v1",
                "api_key_env": "DEEPSEEK_API_KEY",
            }

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    monkeypatch.setitem(
        sys.modules, "db",
        types.SimpleNamespace(get_cursor=lambda: _CountingCur()),
    )

    captured: list = []
    def _orig(*args, **kwargs):
        captured.append(kwargs.get("api_key"))

    from cost.litellm_hook import _wrap_completion
    wrapped = _wrap_completion(_orig)
    for _ in range(5):
        wrapped(model="openai/deepseek-v4-pro", messages=[])

    assert all(k == "sk-cached" for k in captured)
    assert db_hits[0] == 1, (
        f"expected exactly 1 DB hit (first call caches), got {db_hits[0]}"
    )


# ── 5) Fail-open: DB outage doesn't block the call ───────────────────


def test_db_outage_does_not_block_call(monkeypatch):
    """If the DB is down or the schema's missing the registry tables,
    the LLM call must still go through (with no injection). Callers
    that need the key will fail at the API, but the wrapper itself
    must never break the call path."""
    _clear_cache()

    def _crash():
        raise RuntimeError("connection refused")

    monkeypatch.setitem(
        sys.modules, "db",
        types.SimpleNamespace(get_cursor=_crash),
    )

    called = [False]
    def _orig(*args, **kwargs):
        called[0] = True

    from cost.litellm_hook import _wrap_completion
    wrapped = _wrap_completion(_orig)
    wrapped(model="openai/deepseek-v4-pro", messages=[])
    assert called[0], "underlying litellm call must still fire"


def test_unknown_model_does_not_block(monkeypatch):
    """openai/ model not in the registry (e.g. ad-hoc model name).
    No row returned — wrapper passes through with no injection."""
    _clear_cache()
    _install_fake_db(monkeypatch, None)

    captured: dict = {}
    def _orig(*args, **kwargs):
        captured["kwargs"] = kwargs

    from cost.litellm_hook import _wrap_completion
    wrapped = _wrap_completion(_orig)
    wrapped(model="openai/some-unknown-model", messages=[])

    assert "api_key" not in captured["kwargs"]
    assert "messages" in captured["kwargs"]


# ── 6) Empty env var = no injection ──────────────────────────────────


def test_empty_env_var_does_not_inject_empty_key(monkeypatch):
    """If api_key_env points at an env var that's empty/unset, we must
    NOT inject api_key="" (which would override litellm's normal env
    lookup AND fail with a less-useful error message)."""
    _clear_cache()
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    _install_fake_db(monkeypatch, {
        "api_base": "https://api.deepseek.com/v1",
        "api_key_env": "DEEPSEEK_API_KEY",
    })

    captured: dict = {}
    def _orig(*args, **kwargs):
        captured["kwargs"] = kwargs

    from cost.litellm_hook import _wrap_completion
    wrapped = _wrap_completion(_orig)
    wrapped(model="openai/deepseek-v4-pro", messages=[])

    # api_base IS set even when api_key isn't — at least the endpoint
    # is right. api_key falls back to litellm's env-var heuristic
    # (which will surface the same AuthenticationError; that's OK —
    # we want a clear error, not a hidden one).
    assert captured["kwargs"].get("api_key", "MISSING") == "MISSING"
    assert captured["kwargs"].get("api_base") == "https://api.deepseek.com/v1"
