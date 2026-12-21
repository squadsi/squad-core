"""One-time re-present of a project's open questions — ONE at a time
(2026-10-27, owner bug: architecture cards shown as a batch next to a plan
drafted before the answers; four typed answers were dropped by the message
dedup and never recorded).

Recorded as SYSTEM. Nothing is decided on anyone's behalf:
  1. a PROPOSED plan drafted before the answers is withdrawn (status
     superseded, decided_by NULL — gates.withdraw_plan); its cards say so;
  2. every open question keeps its decision; architecture ones get today's
     SHORT card (2026-10-27: header "🏗️ Question n of N · Topic", what to
     decide, ONE recommendation sentence, why, at most one ⚠️ — the repos,
     the owner's words and the plan's text behind 🔎 Details; the project's
     language — architecture.rebuild_question / initiatives/arch_card.py).
     To re-write an open card IN PLACE instead (no new message), use
     scripts/projects_arch_card_refresh.py;
     all but the first wait their turn (queued); their old cards close with
     a plain line;
  3. ONLY the first open question is shown again (approvals.send_question),
     with "Question n of N" — and, with --lost <id>=<HH:MM>, a line saying
     the answer sent at that time didn't reach it (the text was never stored;
     the owner answers again — nothing is guessed).

usage (inside the agent container):
  python -m scripts.projects_questions_represent <tenant_id> <initiative_id> [--lost 160=23:29 ...]
  python -m scripts.projects_questions_represent <tenant_id> <initiative_id> [...] --send
Prints ids / counts only — never project content.
"""
from __future__ import annotations

import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _lost(argv: list) -> dict:
    out = {}
    for i, a in enumerate(argv):
        if a == "--lost":
            for x in argv[i + 1:]:
                if x.startswith("--"):
                    break
                did, _, hm = x.partition("=")
                if did.isdigit() and len(hm) == 5 and hm[2] == ":":
                    out[int(did)] = hm
    return out


async def _main(tenant_id: str, iid: str, send: bool, lost: dict) -> int:
    from chat import actions
    from initiatives import approvals, architecture, gates, plan_store, question_queue, store
    from observability.logging import get_logger
    log = get_logger("scripts.projects_questions_represent")
    ini = store.get(tenant_id, iid)
    if not ini:
        print("NO_PROJECT")
        return 2
    rows = question_queue.open_rows(tenant_id, iid)
    plan = plan_store.pending(tenant_id, iid, ("plan_approval",))
    lang = architecture.project_lang(ini)
    print("STATE status", ini.get("status"), "lang", lang, "open", [r["id"] for r in rows],
          "queued", [r["id"] for r in rows if question_queue.is_queued(r)],
          "plan_pending", (plan or {}).get("id"), "lost", sorted(lost))
    if not rows:
        print("SKIP no open questions")
        return 0
    head = rows[0]
    if not send:
        print("DRY_RUN would withdraw plan", (plan or {}).get("id"), "show", head["id"],
              "queue", [r["id"] for r in rows[1:]], "(add --send)")
        return 0
    if plan:
        ok = await gates.withdraw_plan(tenant_id, iid, int(plan["id"]),
                                       reason="drafted before the architecture answers "
                                              "(re-present 2026-10-27)", lang=lang)
        print("WITHDRAWN plan", plan["id"], ok)

    def _t(en: str, ar: str, a: dict) -> str:
        lg = ((a.get("subject_json") or {}).get("lang") or lang or "en")
        return ar if lg.startswith("ar") else en

    for r in rows:
        dec = store.get_decision(tenant_id, int(r["id"])) or {}
        patch = architecture.rebuild_question(tenant_id, ini, dec, lang) \
            if r.get("subject_kind") == "architecture" else {}
        if int(r["id"]) in lost:
            patch["lost_at"] = lost[int(r["id"])]
        waits = r is not head
        if waits:
            patch["queued"] = True
        if patch:
            store.update_snapshot(tenant_id, int(r["id"]), patch)
        if waits:
            def line(a: dict) -> str:
                return _t("⏳ This question comes back on its turn — one question at a time.",
                          "⏳ هالسؤال رح يرجعلك بدوره — سؤال واحد كل مرة.", a)
        else:
            def line(a: dict) -> str:
                return _t("↻ This card was renewed — the new one is below.",
                          "↻ تجدّدت هالبطاقة — الجديدة تحت.", a)
        n = await actions.close_decision(tenant_id, int(r["id"]), line)
        print("Q", r["id"], "rebuilt", bool(patch.get("q")), "queued", waits,
              "lost_line", int(r["id"]) in lost, "old_cards_closed", n)
    res = await approvals.send_question(tenant_id=tenant_id, initiative=ini,
                                        decision_id=int(head["id"]))
    asked = (res or {}).get("asked") or {}
    print("RESULT shown", head["id"], "sent", asked.get("sent"), "channel", asked.get("channel"))
    log.info("questions_represented", tenant_id=tenant_id, initiative_id=iid, actor="system",
             shown=int(head["id"]), queued=len(rows) - 1, plan_withdrawn=(plan or {}).get("id"))
    return 0 if asked.get("sent") else 1


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print(__doc__)
        sys.exit(2)
    sys.exit(asyncio.run(_main(sys.argv[1], sys.argv[2], "--send" in sys.argv[3:],
                               _lost(sys.argv[3:]))))
