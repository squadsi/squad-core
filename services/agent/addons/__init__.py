"""addons/ — optional chat-platform add-ons (NOT part of squad-core's core).

Core talks to people only through channels.ChannelAdapter (channels/base.py):
plain text + typed cards, plus optional hooks (present_card, update_card,
send_to_person, resolve_actor). Everything platform-specific — Slack Block
Kit, WhatsApp interactive lists, Telegram keyboards, workspace tokens — lives
here (or in a separately installed package) and is registered through the
`squad_core.channels` entry point.

Rule (tests/test_core_addon_boundary.py): no core module imports `addons`
(or any cloud-only module). Add-ons may import core.
"""
