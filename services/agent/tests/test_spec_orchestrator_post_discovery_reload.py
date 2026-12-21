"""test_spec_orchestrator_post_discovery_reload — 2026-05-27.

The stale-session bug found while investigating S-QGQJ9T:
`_run_discovery_phase` writes discovery output via
session_manager.update(sid, data={...}), which only writes to the DB.
The caller's local `session` dict is NOT touched. Every downstream
validator reads `session.get("data")` and sees an empty dict — so:

  - inventory-contradiction backstop never fires
  - duplicate-work backstop never fires
  - routing-contradiction backstop never fires
  - shadow validate_spec_contract sees empty inventory

The fix is one call: reload `session` from DB after
_run_discovery_phase returns, BEFORE the spec_gen flow reads
_disc_data. Source-level tests pin the wiring.

Why source-level, not behavioral: spinning up the full orchestrator
to run a discovery + spec_gen pair touches DB, LLM, atlas, github
tokens — none of which we want to mock for what is fundamentally a
"do you call this function after that one" wiring check.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ORCH = ROOT / "v2" / "orchestration" / "spec_orchestrator.py"


def _orch_src() -> str:
    return ORCH.read_text(encoding="utf-8")


def test_session_reload_after_run_discovery_phase():
    """After `await self._run_discovery_phase(...)` returns False
    (i.e. spec flow continues), the caller must reload `session`
    from the DB. Discovery wrote to DB via session_manager.update
    but the local dict is stale — without reload, all downstream
    validators read an empty data dict."""
    src = _orch_src()
    # The pattern: _run_discovery_phase call, optional early-return
    # block, then reload via get_session_by_id.
    m = re.search(
        r"_discovery_handled = await self\._run_discovery_phase\(.*?\)"
        r".*?"
        r"_fresh = session_manager\.get_session_by_id\(sid\)"
        r"\s*\n"
        r"\s*if _fresh:\s*\n"
        r"\s*session = _fresh",
        src, re.DOTALL,
    )
    assert m, (
        "session reload pattern after _run_discovery_phase is missing — "
        "the local session dict stays stale and downstream backstops "
        "see empty data"
    )


def test_session_reload_is_before_disc_data_read():
    """The reload must happen BEFORE `_disc_data = session.get(\"data\")`.
    If the reload is after the read, the bug stays."""
    src = _orch_src()
    idx_reload = src.find("_fresh = session_manager.get_session_by_id(sid)")
    idx_disc_read = src.find('_disc_data = (session.get("data") or {})')
    assert idx_reload != -1, "reload call missing"
    assert idx_disc_read != -1, "_disc_data read missing"
    assert idx_reload < idx_disc_read, (
        "reload happens AFTER _disc_data is read — discovery's writes "
        "are invisible to the backstops"
    )


def test_session_reload_is_tolerant_of_missing_row():
    """If get_session_by_id returns None (extremely unlikely — session
    was just created in the same handler), don't crash on `None.get`.
    Keep the original `session` reference as fallback."""
    src = _orch_src()
    # Pattern: `if _fresh:` guards before assignment.
    assert "if _fresh:\n                session = _fresh" in src, (
        "reload doesn't guard against None — would NoneType.get crash "
        "downstream if the DB lookup fails"
    )


def test_session_reload_does_not_run_when_discovery_handled():
    """When discovery short-circuited (returned True — sent the report,
    parked the session), the caller returns "" immediately. The reload
    must come AFTER that early-return check, not before — otherwise
    we'd pay a DB round-trip on every parked-session flow."""
    src = _orch_src()
    idx_handled = src.find('if _discovery_handled:')
    idx_return = src.find('return ""', idx_handled)
    idx_reload = src.find("_fresh = session_manager.get_session_by_id(sid)")
    assert idx_handled < idx_return < idx_reload, (
        "reload is positioned before the discovery-handled early-return"
    )
