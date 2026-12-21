# Channels — how squad-core talks to people

Core hands every message to `channels.deliver(OutboundMessage)`; each enabled
`ChannelAdapter` decides whether it owns the message. Inbound messages enter
through one door: `channels.inbound.submit()`.

| Adapter | Built in | What it does |
|---|---|---|
| `web` | yes (default) | keeps messages in an outbox (Redis-shared between API and worker); the Admin UI **Chat & Outbox** page and `bin/squad` read it |
| `log` | yes | structured log line per message |
| `webhook` | yes (when `SQ_CHANNEL_WEBHOOK_URL` is set) | POSTs JSON to your endpoint (bridge to anything) |
| chat platforms | add-ons | `services/agent/addons/` or a package registering the `squad_core.channels` entry point; enable with `SQ_CHANNELS=web,log,<name>` |

## Capabilities instead of platform names

Core never branches on a platform name (enforced by
`tests/test_core_no_platform_names.py`). Whatever differs between chats is
declared by the conversation's adapter:

| Capability | Meaning in core |
|---|---|
| `threads` | one thread per request: replies, routing and session isolation are scoped to it |
| `reply_quotes` | a reply quotes the message it answers (follow-ups find their request) |
| `person_chat` | a person's chat: request anchors, status reactions, owner-minimal and plain-language rules apply |
| `phone_addressed` | recipients are phone numbers of known users |
| `project_prefix` | no threads, so project messages carry the project name on top |
| `single_card_digits` | a bare digit answers the only open card |
| `replies_via_send` | replies to an inbound message are forwarded through the send pipeline |
| `session_by_user_id`, `multi_select`, `inline_buttons`, `is_shared_chat()` | session keys, card shapes, personal cards never in group chats |
| `markup` (`MarkupDialect`) | how generic Markdown is rendered (bold/italic/strike wraps, link style, bullet glyph) |
| `max_message_chars` | split size |
| `status_reactions`, `step_reactions`, `stage_reactions` | reaction per request / step / pipeline stage (none = text only) |
| `display_name` | how people call the channel in cards ("by Sara · <name>") |

Optional hooks (core falls back to text when an add-on does not implement
them — `channels.registry.has_hook`): `present_card`, `update_card`,
`send_to_person`, `resolve_actor`, `person_handles`, `format_links`.

The platform profiles that used to be hard-coded in core live in
`addons/chat_profiles.py` and the adapters in `addons/slack`,
`addons/whatsapp`, `addons/telegram` (WhatsApp and Telegram are transport-less
profiles a channel package subclasses).

## Writing an add-on

```python
from channels.base import ChannelAdapter, MarkupDialect, OutboundMessage

class MatrixAdapter(ChannelAdapter):
    name = "matrix"
    person_chat = True
    threads = True
    markup = MarkupDialect(bold="**", italic="_", strike="~~", links="keep")
    max_message_chars = 30000

    async def send(self, msg: OutboundMessage) -> str | None:
        ...  # post msg.text to msg.chat_id; return the platform message id
```

Register it under `[project.entry-points."squad_core.channels"] matrix = "pkg:MatrixAdapter"`
and post inbound messages to `channels.inbound.submit(sender=…, text=…, channel="matrix", chat_id=…)`.
