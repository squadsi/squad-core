"""One-time re-present of a project's guided card (2026-10-26 guided flow).

Projects that were already waiting when the guided flow shipped got the old
plain message. This shows their decision-maker the NEW card once — tracker +
what exists + the first open decision as buttons (or the one next step).
Recorded as system (log 'guide_represented', actor=system); it changes no
project state (only the card's ui_actions row is created).

usage (inside the agent container):
  python -m scripts.projects_guided_represent <tenant_id> <initiative_id>          # dry run
  python -m scripts.projects_guided_represent <tenant_id> <initiative_id> --send
Prints ids / stage / counts only — never project content.
"""
from __future__ import annotations

import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


async def _main(tenant_id: str, iid: str, send: bool) -> int:
    from chat import cards, guide_cards
    from initiatives import guide, store
    ini = store.get(tenant_id, iid)
    if not ini:
        print("NO_PROJECT")
        return 2
    f = guide.facts(tenant_id, ini)
    print("STAGE", guide.current_stage(f), "status", f.status, "decisions_open",
          f.conflicts_open, "checks", f.questions, "cards", cards.cards_enabled(tenant_id),
          "archived", f.archived)
    if f.status != "inventory_review" or f.archived:
        print("SKIP not waiting in the inventory review")
        return 0
    if not send:
        print("DRY_RUN (add --send)")
        return 0
    res = await guide_cards.inventory_ready(tenant_id, iid, {}, trigger="represent")
    print("RESULT", {k: (res or {}).get(k) for k in ("sent", "channel", "error")})
    return 0 if (res or {}).get("sent") else 1


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print(__doc__)
        sys.exit(2)
    sys.exit(asyncio.run(_main(sys.argv[1], sys.argv[2], "--send" in sys.argv[3:])))
