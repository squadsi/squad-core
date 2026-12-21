"""chat/ — one chat UX across Slack, WhatsApp and Telegram (CHAT-UX-PLAN.md).

P0: schema (alembic 095/096) + identity backfill (backfill.py).
P1: decision cards — cards.py,
    repo.py (ui_actions + conversation_context SQL), actions.py (ActionRouter:
    deliver, click, re-authorize, idempotent claim, close copies everywhere),
    pending.py ("Change" → next message, last-used channel), render_slack.py
    (Block Kit), render_text.py (fallback), slack_actions.py (the one Slack
    click handler for the HTTP + Socket Mode paths).
P2: WhatsApp — render_short.py (numbered text on Baileys, interactive
    buttons/list on Cloud API / 360dialog inside the 24h window), typed.py
    ('1'/'2' via numbered_map, approve/change/skip words on any channel,
    WhatsApp button replies 'sqa:…'), WA follow-up after a decision, flag
    chat-buttons-wa (default off; internal tenant only), hourly cleanup
    (repo.cleanup via worker cron cleanup_ui_actions).
P3: intents.py (plain-language router: rules → Jev shadow → LLM, EN + AR),
    resolver.py (project by name / fuzzy / context / open gate — no ids),
    ui.py (menu / projects / confirm / ask / pick cards: personal, single-
    use), router.py (the _handle_v2_message hook, :
    shadow by default, on = internal tenant), eval_intents.py (labelled
    eval + confusion matrix); a bare digit on WhatsApp answers the user's
    only open card (typed._digit_single).
P4–P5: Telegram v2 transport, linking, groups.
Keeps the commands/ "no v2 imports" rule: v2 is only imported lazily here.
"""
