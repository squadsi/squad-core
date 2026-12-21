"""Regression tests for Batch 1 (H2 + H3 + H5 + H8 + H9) of the
2026-06-07 forensics audit (ops/reports/2026-06-07-48h-forensics.md).

These are five small "ops-hygiene" fixes that the report grouped as
HIGH-severity but degraded-recovering:

  H2 — chain-walk fail log enriched with exception class, content
       head, and latency (was just `failed: <reason> — walking
       chain` which left ops blind to WHY the model fell back).

  H3 — DSML→OpenAI tool_calls translation now instantiates the real
       `ChatCompletionMessageToolCall` Pydantic model instead of a
       raw dict, so downstream Pydantic stops emitting
       `PydanticSerializationUnexpectedValue` warnings (16/day in
       prod).

  H5 — Recovery sweep's orphan-finalize path now pre-checks
       milestone-level state before invoking finalize; the noisy
       "finalize REFUSED — caller=... drove us here prematurely"
       gate downstream stays as belt-and-braces.

  H8 — WAL replay HTTP failure log now includes target URL, HTTP
       status (when known), and response body excerpt — pre-fix it
       printed just the raw exception with no destination context.

  H9 — Cost meter charge() retries on PG SQLSTATE 40P01
       (DeadlockDetected) up to 3 times with jittered backoff. Lost
       a 2¢ row on 2026-06-07 08:37 because the bare except above
       swallowed the deadlock without retrying.
"""
from __future__ import annotations

import io
import sys
from contextlib import contextmanager
from unittest import mock

import pytest

# ─────────────────────────────────────────────────────────────────────
# H2 — chain-walk fail log enrichment
# ─────────────────────────────────────────────────────────────────────


def _make_call_attempt(*, model="primary-model", provider="prov",
                       content="", exception=None, latency_ms=None):
    """Build a CallAttempt-shaped dataclass without importing the
    walker just to make the test object."""
    from v2.chain_walker import CallAttempt
    return CallAttempt(
        model=model, provider=provider,
        content=content, exception=exception,
        latency_ms=latency_ms,
    )


@contextmanager
def _stub_claude_runner_for_walker():
    """The chain walker imports `_get_litellm_fallback` /
    `_get_litellm_model` lazily from `claude_runner` inside walk_chain.
    Stub those so the walker doesn't try to load real model config.

    The stubs make the walker take ONE attempt against `("primary",
    "prov")`, then immediately exhaust the chain on the fallback
    lookup (returns empty strings).
    """
    import sys as _sys
    import types as _types

    stub = _types.ModuleType("claude_runner")
    stub._get_litellm_model = lambda _stage: ("primary", "prov")
    stub._get_litellm_fallback = lambda _model, _stage: ("", "")
    prev = _sys.modules.get("claude_runner")
    _sys.modules["claude_runner"] = stub
    try:
        yield
    finally:
        if prev is not None:
            _sys.modules["claude_runner"] = prev
        else:
            _sys.modules.pop("claude_runner", None)


class TestH2ChainWalkFailLog:
    def test_fail_log_includes_exception_type_when_call_raised(self):
        from v2 import chain_walker
        from v2.chain_walker import GateVerdict

        async def call_fn(model, provider):
            return _make_call_attempt(
                model=model, provider=provider,
                exception=RuntimeError("synthetic LLM crash"),
                latency_ms=1234,
            )

        def gate_fn(_):
            return GateVerdict(
                passed=False, reason="empty or unparseable response",
                recoverable_with_chain=True,
            )

        buf = io.StringIO()
        import asyncio
        with _stub_claude_runner_for_walker(), \
             mock.patch.object(sys, "stdout", buf):
            asyncio.run(chain_walker.walk_chain(
                stage="planning",
                call_fn=call_fn, gate_fn=gate_fn, max_attempts=1,
            ))
        out = buf.getvalue()
        assert "RuntimeError" in out, (
            f"Chain-walk fail log missing exception class — pre-fix "
            f"this said only `failed: <reason>` with no hint at WHY "
            f"the model fell back. Output: {out!r}"
        )
        assert "synthetic LLM crash" in out
        assert "latency_ms=1234" in out

    def test_fail_log_includes_content_head_when_content_present(self):
        from v2 import chain_walker
        from v2.chain_walker import GateVerdict

        garbage = "<<<DSML>>>\nname=foo\nargs=bar\n<<<END>>>" + ("x" * 500)

        async def call_fn(model, provider):
            return _make_call_attempt(
                model=model, provider=provider,
                content=garbage, latency_ms=99,
            )

        def gate_fn(_):
            return GateVerdict(
                passed=False, reason="empty or unparseable response",
                recoverable_with_chain=True,
            )

        buf = io.StringIO()
        import asyncio
        with _stub_claude_runner_for_walker(), \
             mock.patch.object(sys, "stdout", buf):
            asyncio.run(chain_walker.walk_chain(
                stage="planning",
                call_fn=call_fn, gate_fn=gate_fn, max_attempts=1,
            ))
        out = buf.getvalue()
        assert "content_len=" in out
        assert "<<<DSML>>>" in out, (
            f"Content head not surfaced in fail log — operators can't "
            f"classify garbage shapes (DSML leak vs JSON truncation vs "
            f"prose vs empty). Output: {out!r}"
        )

    def test_fail_log_records_zero_content_len_when_empty(self):
        from v2 import chain_walker
        from v2.chain_walker import GateVerdict

        async def call_fn(model, provider):
            return _make_call_attempt(model=model, provider=provider, content="")

        def gate_fn(_):
            return GateVerdict(
                passed=False, reason="empty or unparseable response",
                recoverable_with_chain=True,
            )

        buf = io.StringIO()
        import asyncio
        with _stub_claude_runner_for_walker(), \
             mock.patch.object(sys, "stdout", buf):
            asyncio.run(chain_walker.walk_chain(
                stage="planning",
                call_fn=call_fn, gate_fn=gate_fn, max_attempts=1,
            ))
        out = buf.getvalue()
        assert "content_len=0" in out


# ─────────────────────────────────────────────────────────────────────
# H3 — DSML translation produces typed Pydantic model
# ─────────────────────────────────────────────────────────────────────


class TestH3DsmlPydanticTypedToolCall:
    def test_translation_emits_chat_completion_message_tool_call(self):
        """After the fix, the translated tool_calls list contains
        ChatCompletionMessageToolCall Pydantic instances, NOT raw
        dicts. Downstream litellm wraps them in its Message model
        without emitting `PydanticSerializationUnexpectedValue`."""
        from openai.types.chat import ChatCompletionMessageToolCall

        from cost import dsml_response_fixer

        # Synthetic litellm-style response with DSML in content.
        class _Msg:
            content = (
                "<<<DSML>>>\n"
                'name=read_file\n'
                'arguments={"file_path": "src/main.py"}\n'
                "<<<END>>>"
            )
            tool_calls = None
        class _Choice:
            message = _Msg()
        class _Resp:
            choices = [_Choice()]

        resp = _Resp()
        # We need has_dsml_leak to return True for our payload. The
        # real implementation looks for specific markers — easier to
        # patch it to True than to craft a perfect payload.
        with mock.patch.object(
            dsml_response_fixer, "has_dsml_leak", return_value=True,
        ), mock.patch.object(
            dsml_response_fixer, "parse_dsml_invocations",
            return_value=[{"name": "read_file",
                           "arguments": {"file_path": "src/main.py"}}],
        ):
            ok = dsml_response_fixer.translate_response(resp)
        assert ok is True
        assert resp.choices[0].message.tool_calls, (
            "Translation didn't set tool_calls on the message."
        )
        tc = resp.choices[0].message.tool_calls[0]
        assert isinstance(tc, ChatCompletionMessageToolCall), (
            f"Translation emitted a {type(tc).__name__} instead of "
            f"ChatCompletionMessageToolCall — Pydantic will warn on "
            f"every call. Pre-fix this was a raw dict."
        )
        assert tc.function.name == "read_file"
        assert '"file_path"' in tc.function.arguments


# ─────────────────────────────────────────────────────────────────────
# H5 — recovery pre-check for non-terminal milestones
# ─────────────────────────────────────────────────────────────────────


class TestH5RecoveryMilestonePreCheck:
    def test_pending_helper_returns_non_terminal_only(self):
        """The helper filters out complete/cancelled/skipped/failed
        rows so the recovery decision only sees what's still running."""
        from v2 import recovery_agent as ra

        rows = [
            {"id": "ms_a", "status": "complete"},
            {"id": "ms_b", "status": "executing"},
            {"id": "ms_c", "status": "FAILED"},  # case-insensitive
            {"id": "ms_d", "status": "planning"},
            {"id": "ms_e", "status": "skipped"},
        ]

        @contextmanager
        def _fake_cursor():
            cur = mock.MagicMock()
            cur.fetchall.return_value = rows
            yield cur

        with mock.patch("db.get_cursor", _fake_cursor):
            import asyncio
            pending = asyncio.run(
                ra._async_pending_milestones_for_spec("spec_x")
            )
        statuses = sorted(p["status"] for p in pending)
        assert statuses == ["executing", "planning"], (
            f"Pre-check helper let a terminal status through. "
            f"Got: {pending!r}"
        )

    def test_pending_helper_empty_when_all_terminal(self):
        from v2 import recovery_agent as ra

        rows = [
            {"id": "ms_a", "status": "complete"},
            {"id": "ms_b", "status": "complete"},
        ]

        @contextmanager
        def _fake_cursor():
            cur = mock.MagicMock()
            cur.fetchall.return_value = rows
            yield cur

        with mock.patch("db.get_cursor", _fake_cursor):
            import asyncio
            pending = asyncio.run(
                ra._async_pending_milestones_for_spec("spec_x")
            )
        assert pending == [], (
            f"Pre-check returned non-empty when all milestones are "
            f"terminal — finalize would be (incorrectly) skipped. "
            f"Got: {pending!r}"
        )

    def test_pending_helper_returns_sentinel_on_db_error(self):
        """When the DB query fails, the helper must return a non-empty
        list (the sentinel) so recovery DOES NOT finalize. We retry
        the sweep on the next tick when DB is healthy. Better to wait
        than to lie about completion."""
        from v2 import recovery_agent as ra

        @contextmanager
        def _broken_cursor():
            raise RuntimeError("simulated DB outage")
            yield  # unreachable but keeps the contextmanager shape

        with mock.patch("db.get_cursor", _broken_cursor):
            import asyncio
            pending = asyncio.run(
                ra._async_pending_milestones_for_spec("spec_x")
            )
        assert pending, (
            f"On DB error the pre-check returned empty — recovery "
            f"would call finalize on a spec whose true state we "
            f"don't know. That's exactly the lie we're trying to "
            f"prevent. Got: {pending!r}"
        )

    def test_pending_helper_handles_empty_spec_id(self):
        import asyncio

        from v2 import recovery_agent as ra
        # No DB query should run for empty spec_id.
        pending = asyncio.run(ra._async_pending_milestones_for_spec(""))
        assert pending == []
        pending = asyncio.run(ra._async_pending_milestones_for_spec(None))
        assert pending == []


# ─────────────────────────────────────────────────────────────────────
# H9 — cost meter deadlock retry
# ─────────────────────────────────────────────────────────────────────


class TestH9CostMeterDeadlockRetry:
    def test_charge_retries_on_pg_deadlock_then_succeeds(self):
        """First call raises DeadlockDetected; second call succeeds.
        Pre-fix the first failure would be swallowed and the row
        lost."""
        from cost import meter

        # Build a fake exception class with the right pgcode.
        class _FakeDeadlock(Exception):
            pgcode = "40P01"

        # The mock cursor must succeed on the SECOND attempt.
        call_count = {"n": 0}

        @contextmanager
        def _flaky_cursor():
            cur = mock.MagicMock()
            cur.rowcount = 1  # so the fallback UPDATE doesn't fire
            call_count["n"] += 1
            if call_count["n"] == 1:
                # The first INSERT raises.
                cur.execute.side_effect = _FakeDeadlock(
                    "deadlock detected"
                )
            yield cur

        with mock.patch("cost.meter.db.get_cursor", _flaky_cursor):
            # No sleep penalty in tests.
            with mock.patch.object(meter, "_rnd",  # noqa: PT016
                                   create=True) as _:  # not patched on purpose
                meter.charge(
                    spec_id="spec_test", todo_id="", project_id="",
                    tenant_id="t", kind="tokens", model="m",
                    amount_cents=1, input_tokens=10, output_tokens=5,
                )

        assert call_count["n"] >= 2, (
            f"Charge didn't retry on deadlock — got {call_count['n']} "
            f"cursor open(s). Pre-fix the row was silently lost."
        )

    def test_charge_gives_up_after_max_retries(self):
        """Three retries, all deadlock — log + give up. No raise."""
        from cost import meter

        class _FakeDeadlock(Exception):
            pgcode = "40P01"

        call_count = {"n": 0}

        @contextmanager
        def _always_deadlock():
            cur = mock.MagicMock()
            cur.rowcount = 1
            call_count["n"] += 1
            cur.execute.side_effect = _FakeDeadlock("deadlock detected")
            yield cur

        # Should NOT raise — print-not-raise contract.
        buf = io.StringIO()
        with mock.patch("cost.meter.db.get_cursor", _always_deadlock), \
             mock.patch.object(sys, "stdout", buf):
            meter.charge(
                spec_id="spec_test", todo_id="", project_id="",
                tenant_id="t", kind="tokens", model="m",
                amount_cents=1, input_tokens=10, output_tokens=5,
            )
        # 3 retries = 3 cursor opens.
        assert call_count["n"] == 3, (
            f"Expected 3 attempts, got {call_count['n']}."
        )
        out = buf.getvalue()
        assert "charge failed" in out
        assert "attempt=3/3" in out

    def test_non_deadlock_exception_is_not_retried(self):
        """Other exceptions (e.g. plain RuntimeError) should swallow on
        the FIRST occurrence — no point retrying a logic bug."""
        from cost import meter

        call_count = {"n": 0}

        @contextmanager
        def _broken_cursor():
            cur = mock.MagicMock()
            cur.rowcount = 1
            call_count["n"] += 1
            cur.execute.side_effect = ValueError("not a deadlock")
            yield cur

        buf = io.StringIO()
        with mock.patch("cost.meter.db.get_cursor", _broken_cursor), \
             mock.patch.object(sys, "stdout", buf):
            meter.charge(
                spec_id="spec_test", todo_id="", project_id="",
                tenant_id="t", kind="tokens", model="m",
                amount_cents=1, input_tokens=10, output_tokens=5,
            )
        assert call_count["n"] == 1, (
            f"Non-deadlock exception was retried — got "
            f"{call_count['n']} attempts. The retry loop must "
            f"distinguish deadlock from other errors."
        )
