"""Smoke test for the /health/live-specs probe.

This endpoint is the data source for the pre-push deploy guard
(scripts/git-hooks/pre-push). Contract:
  - GET /health/live-specs, no auth
  - Returns {ok, live_specs (int), active_sessions (int), by_state}
  - On DB error: {ok: false, error: ...} — hook treats as "allow with
    warning" (we don't want a flaky DB to lock out all deploys).

Test the route is registered, returns the right schema, and is
unauthenticated (so the hook doesn't need an admin token in shell
history).
"""

from __future__ import annotations

from pathlib import Path

_AGENT_ROOT = Path(__file__).resolve().parents[1]
_MAIN = _AGENT_ROOT / "main.py"


def test_route_is_registered():
    """The /health/live-specs route must exist on the app."""
    src = _MAIN.read_text(encoding="utf-8")
    assert '@app.get("/health/live-specs"' in src, (
        "/health/live-specs route missing — pre-push deploy guard "
        "depends on this endpoint"
    )


def test_route_is_unauthenticated():
    """No `Depends(verify_admin_token)` on this endpoint. The hook
    runs in dev environments where admin tokens shouldn't be required
    just to deploy."""
    src = _MAIN.read_text(encoding="utf-8")
    block_start = src.find('@app.get("/health/live-specs"')
    assert block_start > 0
    block_end = src.find("\n\n\n", block_start)
    block = src[block_start:block_end if block_end > 0 else block_start + 4000]
    assert "verify_admin_token" not in block, (
        "/health/live-specs must NOT require admin token — pre-push "
        "hook would need to leak tokens into shell history"
    )


def test_response_schema_has_live_specs_field():
    """The hook reads `live_specs` (int). If the field name drifts,
    every push gets allowed (hook's safe-fallback). Anchor the name."""
    src = _MAIN.read_text(encoding="utf-8")
    block_start = src.find("def health_live_specs(")
    assert block_start > 0, "health_live_specs handler missing"
    # The return dict must explicitly include the live_specs key.
    block = src[block_start:block_start + 5000]
    assert '"live_specs": total' in block, (
        "Response must include `live_specs: <count>` — pre-push "
        "hook parses this exact field"
    )
    # And the ok flag (used to short-circuit on errors).
    assert '"ok": True' in block
    assert '"ok": False' in block, (
        "Error path must set ok=False so the hook can fall through "
        "to the safe-allow branch"
    )




