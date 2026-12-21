"""Edit A (SOTA-prompt study): the executor constitution gains a flag-gated
grounding law forbidding invention of routes/endpoints/DTOs/paths — the
TICKET-404 class that route_existence keeps SILENT. Source-level guard (the
module can't import under the test's Python; CI runs behaviour). Locks the
wiring so a refactor can't silently drop it."""
from __future__ import annotations

from pathlib import Path

_CR = (Path(__file__).resolve().parents[1] / "claude_runner.py").read_text(
    encoding="utf-8")


def test_grounding_block_present_and_names_routes():
    assert "_GROUNDING_BLOCK" in _CR
    # the actual gap: name routes/endpoints/DTOs, not just file paths
    assert "route, endpoint, DTO" in _CR
    assert "Never invent a file path, route" in _CR
