"""test_backstops_shared_across_paths — 2026-05-27.

The S-50KTPW incident: a CRM spec routed through the post-discovery
handler (`_handle_new_message_post_discovery`) shipped 6 todos —
4 of which duplicated `complete` inventory components, and Main App
was dropped entirely — because that handler had ZERO post-spec_gen
backstops. The four backstops (shadow validator, inventory-
contradiction, duplicate-work + deterministic drop, routing-
contradiction) only lived inline in `_handle_new_message`, so any
spec produced from a customer reply to a discovery question skipped
them all.

This commit extracted the four backstops into a single shared method
`_apply_post_specgen_backstops` and called it from BOTH handler paths.

These tests pin:
  1. The helper method exists and is async.
  2. Both handlers call it (no path can skip backstops by being a
     different entry point in the future).
  3. The legacy inline blocks are gone from `_handle_new_message`
     (no duplicate code path that could drift).
  4. The helper contains all four backstops by name marker.
"""
from __future__ import annotations

from pathlib import Path

ORCH = (
    Path(__file__).resolve().parents[1]
    / "v2" / "orchestration" / "spec_orchestrator.py"
)


def _src() -> str:
    return ORCH.read_text(encoding="utf-8")


def test_apply_post_specgen_backstops_method_exists():
    """The extracted helper must exist and be async."""
    src = _src()
    assert "async def _apply_post_specgen_backstops(" in src, (
        "_apply_post_specgen_backstops method missing — backstops "
        "have no shared home"
    )


def test_helper_contains_all_four_backstops():
    """All four backstop banners must be inside the helper method,
    not scattered across other locations."""
    src = _src()
    _start = src.find("async def _apply_post_specgen_backstops(")
    assert _start != -1
    _end = src.find("\n    def _judge_duplicate_todos(", _start)
    assert _end > _start
    body = src[_start:_end]
    assert "Shadow contract validator" in body
    assert "Inventory-contradiction backstop" in body
    assert "Duplicate-work backstop" in body
    assert "Routing-contradiction backstop" in body


def test_handle_new_message_calls_the_helper():
    """The original handler must call the helper, not run inline
    backstop code. Anchor on the unique await pattern + arg names."""
    src = _src()
    _start = src.find("async def _handle_new_message(")
    _end = src.find("\n    async def ", _start + 1)
    body = src[_start:_end if _end > 0 else len(src)]
    assert "await self._apply_post_specgen_backstops(" in body, (
        "_handle_new_message does not call the shared backstop helper"
    )


def test_handle_new_message_post_discovery_calls_the_helper():
    """The post-discovery handler — THE one that was missing
    backstops before — must now call the helper. This is the actual
    regression fix."""
    src = _src()
    _start = src.find("async def _handle_new_message_post_discovery(")
    _end = src.find("\n    async def ", _start + 1)
    body = src[_start:_end if _end > 0 else len(src)]
    assert "await self._apply_post_specgen_backstops(" in body, (
        "_handle_new_message_post_discovery still skips the backstops "
        "— this is the S-50KTPW regression path. Both handlers MUST "
        "call _apply_post_specgen_backstops."
    )


def test_no_inline_backstop_block_in_handle_new_message():
    """The legacy inline backstop blocks must NOT exist inside
    _handle_new_message anymore — otherwise we'd run the backstops
    twice (once via helper, once inline) and could drift over time.

    Anchor: the inline blocks each had distinctive `_inv_gaps = [`
    and `_complete_components = [` list comprehensions at top level.
    After extraction, those list-comp assignments ONLY exist inside
    the helper method.
    """
    src = _src()
    _hnm_start = src.find("async def _handle_new_message(")
    _hnm_end = src.find("\n    async def ", _hnm_start + 1)
    hnm_body = src[_hnm_start:_hnm_end]
    # The inline-backstop's signature pattern was these locals
    # initialized OUTSIDE a helper. Inside _handle_new_message they
    # MUST be gone now.
    assert "_inv_gaps = [" not in hnm_body, (
        "_handle_new_message still has inline _inv_gaps list comp — "
        "legacy inventory-contradiction block not deleted"
    )
    assert "_complete_components = [" not in hnm_body, (
        "_handle_new_message still has inline _complete_components — "
        "legacy duplicate-work block not deleted"
    )


def test_helper_returns_tuple_of_result_and_parsed():
    """Callers must rebind both because a forced regenerate replaces
    the dict reference. Pin the signature so a future 'simplification'
    that returns just parsed (or mutates in-place only) doesn't
    silently break the regen path."""
    src = _src()
    _start = src.find("async def _apply_post_specgen_backstops(")
    _end = src.find("\n    def _judge_duplicate_todos(", _start)
    body = src[_start:_end]
    assert "-> tuple[dict, dict]:" in body
    assert "return result, parsed" in body
