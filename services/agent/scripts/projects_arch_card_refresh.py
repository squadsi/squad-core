"""One-off, SYSTEM: re-write a project's open architecture cards IN PLACE in
the short layout (2026-10-27, owner: the card was "overlapping,
unreadable, unordered").

For every OPEN architecture question of the project (decision_log proposed,
subject_kind 'architecture'):
  1. its snapshot texts are rebuilt (architecture.rebuild_question — the
     short body, 🔎 details, the project's language). Queued ones are rebuilt
     too, so they come up short on their turn;
  2. every OPEN card already on screen for it is re-written on the SAME
     message (Slack chat.update / Telegram editMessageText) with today's
     header ("🏗️ Question n of N · Topic") and the buttons ✅ · ✏️ · ❓ · 🔎.

Nothing is answered, decided or re-sent: the decision status, the queue, the
escalation timers and the card's claim state never change; no new message is
posted. The "lost answer" notice stays when the snapshot has it.

usage (inside the agent container):
  python -m scripts.projects_arch_card_refresh <tenant_id> <initiative_id>          # dry run
  python -m scripts.projects_arch_card_refresh <tenant_id> <initiative_id> --send
Prints ids / counts only — never project content.
"""
from __future__ import annotations

import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _technical(tenant_id: str, user_id: str) -> bool:
    from initiatives import store
    from initiatives.notify import is_plain_audience
    try:
        return not is_plain_audience(store.get_user(user_id, tenant_id) or {})
    except Exception:
        return True


async def _main(tenant_id: str, iid: str, send: bool) -> int:
    from chat import actions, cards, repo
    from initiatives import approvals, architecture, question_queue, store
    from observability.logging import get_logger
    log = get_logger("scripts.projects_arch_card_refresh")
    ini = store.get(tenant_id, iid)
    if not ini:
        print("NO_PROJECT")
        return 2
    rows = [r for r in question_queue.open_rows(tenant_id, iid)
            if r.get("subject_kind") == "architecture"]
    lang = architecture.project_lang(ini)
    print("STATE lang", lang, "open_arch", [int(r["id"]) for r in rows])
    updated = 0
    for r in rows:
        did = int(r["id"])
        dec = store.get_decision(tenant_id, did) or {}
        before = dict(status=dec.get("status"), decided_by=dec.get("decided_by"))
        patch = architecture.rebuild_question(tenant_id, ini, dec, lang)
        if not patch.get("q"):
            print("Q", did, "SKIP not rebuildable")
            continue
        acts = repo.open_for_decision(tenant_id, did)
        if not send:
            print("Q", did, "DRY_RUN would rebuild; open cards", [a["id"] for a in acts])
            continue
        store.update_snapshot(tenant_id, did, patch)
        dec = store.get_decision(tenant_id, did) or {}
        assert dict(status=dec.get("status"), decided_by=dec.get("decided_by")) == before
        en, ar = approvals.arch_card_texts(tenant_id, iid, dec)
        for a in acts:
            if a.get("kind") == "consult":
                continue
            alang = ((a.get("subject_json") or {}).get("lang") or lang or "en")
            body = ar if alang.startswith("ar") else en
            kind = cards.decision_kind(dec, "A")
            card = cards.build(kind, body, iid=iid, did=did, lang=alang,
                               technical=_technical(tenant_id, a.get("actor_user_id") or ""),
                               details=True)
            if card is None or not repo.refresh_card(a["id"], body=card.text,
                                                     options=card.options(),
                                                     footer=card.footer):
                print("Q", did, "card", a["id"], "not open any more")
                continue
            fresh = repo.get_action(a["id"]) or a
            n = await actions.update_copies(tenant_id, [fresh], status="")
            updated += n
            print("Q", did, "card", a["id"], "kind", kind, "copies_updated", n)
        log.info("arch_card_refreshed", tenant_id=tenant_id, initiative_id=iid, decision_id=did,
                 actor="system", cards=len(acts))
    print("RESULT copies_updated", updated)
    return 0


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print(__doc__)
        sys.exit(2)
    sys.exit(asyncio.run(_main(sys.argv[1], sys.argv[2], "--send" in sys.argv[3:])))
