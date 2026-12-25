"""
shared.py — Shared utilities used by main.py, api/admin.py, handlers/*.py
Contains: wa_send, missions_mgr, indexing helpers, diff utils.
"""
import asyncio
import json
import os

import httpx

from observability.log_privacy import text_tag

# Legacy: URL of an external WhatsApp bridge. Unused by core transport (see channels/).
WA_URL = os.getenv("WHATSAPP_SERVICE_URL", "")


# ── Helper: typing indicator ─────────────────────────────────────────

async def typing_keepalive(phone: str, stop_event: asyncio.Event, channel: str = "web", chat_id: str = ""):
    """Keep the channel's typing indicator alive until stop_event is set (adapters
    without a typing API ignore it)."""
    try:
        while not stop_event.is_set():
            await wa_typing(phone, True, channel=channel, chat_id=chat_id)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=8)
                break
            except asyncio.TimeoutError:
                pass
    finally:
        await wa_typing(phone, False, channel=channel, chat_id=chat_id)








# ── Helper: send WhatsApp message ─────────────────────────────────────
_WA_MAX_LENGTH = 3800

async def wa_send(phone: str, message: str, channel: str = "web", chat_id: str = None):
    """Sends a message to the correct channel via WhatsApp service. Auto-chunks long messages.

    Returns the channel-native message handle for the FIRST chunk
    (Slack `ts`, WhatsApp `wamid`, Telegram `message_id`), or None on
    shadow-mode / skipped-user / send failure. Callers that don't need
    the handle can ignore the return value — every existing caller does
    exactly that (this is a pure additive change).
    """
    # Local-shadow guard: when LOCAL_SHADOW_MODE=true, this process is a
    # SECOND subscriber to Slack/WhatsApp events running alongside prod
    # for testing purposes. Prod owns the user-visible reply; local
    # logs what it WOULD have sent so the developer can verify behavior
    # without the user receiving two replies.
    import os as _shadow_os
    if (_shadow_os.getenv("LOCAL_SHADOW_MODE", "") or "").strip().lower() == "true":
        print(
            f"[shadow] WOULD SEND to {channel}:{phone or chat_id} ({text_tag(message)})",
            flush=True,
        )
        return None

    # Epics sink: a headless epic-spec session (channel="epic",
    # phone="epic:<epic_id>:<spec_id>") has NO human — its pipeline messages are
    # captured into epic_events, never POSTed to the WA/Slack service (which would
    # route to an undefined recipient and be lost). AFTER the shadow guard so a
    # shadow process doesn't double-write epic_events (fable fix). See v2/epics/driver.py.
    if channel == "epic":
        try:
            from v2.epics.driver import parse_epic_phone, record_epic_msg
            parsed = parse_epic_phone(phone)
            if parsed:
                record_epic_msg(parsed[0], phone, message)
        except Exception as _epic_e:  # noqa: BLE001
            from observability.logging import get_logger
            get_logger("squadcode.shared").debug(
                "epic sink route skipped: %s", type(_epic_e).__name__)
        return None

    # Web sink: a portal user's headless web session (channel="web",
    # phone="web:<user_id>") has no messaging channel — its pipeline messages
    # are captured into web_events for the portal to poll, never POSTed to
    # WA/Slack (which would route to an undefined recipient). Mirrors the epic
    # sink above. at the intake side; the sink itself is
    # harmless when unused (nothing sends channel="web" unless the flag is on).
    # Guard: don't send to removed WhatsApp users.
    # Skip this check for non-WhatsApp channels — Slack/Telegram IDs are
    # not phone numbers and would always fail the phone-lookup.
    import channels as _channels
    if _channels.capability(channel or "", "phone_addressed"):
        from identity.resolver import is_known_user
        if not is_known_user(phone):
            print(f"[wa_send] SKIPPED: {phone} is not a known user (removed?)")
            return None

    # owner-chat-minimal (owner 2026-11-22): while a request runs, only its final result, questions and the
    # merge notice reach the owner's chat — every other request message goes to the request's PR (v2/owner_minimal).
    from v2 import owner_minimal as _owner_min
    message = await _owner_min.gate(phone, message, channel or "web", chat_id)
    if message is None:
        return None
    # Request-only readers (role without view_code, identity/permissions.py) never get a pull-request /
    # commit / branch / file link in chat (judges' finding 25 Dec 2026, security/code_visibility.py).
    from security import code_visibility as _code_vis
    message = _code_vis.redact_for_recipient(phone, message)
    if not (message or "").strip():
        return None

    # Customer policy (2026-10-20): reply under the customer's ORIGINAL
    # message, status-only bubbles become a reaction swap on it, and the text
    # is rendered for the reader (plain language for non-technical users, the
    # request's language). See v2/customer_outbound.py. Never blocks a send.
    from v2.customer_outbound import Prepared, prepare
    try:
        prepared = await prepare(phone, message, channel or "web", chat_id)
    except Exception as _prep_err:  # noqa: BLE001
        from observability.logging import get_logger
        get_logger("squadcode.shared").warning(
            "wa_send.prepare_failed", error=str(_prep_err)[:160])
        prepared = Prepared(message)
    if prepared.text is None:
        return None
    message = prepared.text
    # owner-msg-gate (owner 2026-11-19): the LAST check on the final owner text — no internal
    # commands, no «?» names, one register, no English sentences in Arabic, no repeated warning.
    from v2 import owner_gate as _owner_gate
    message = await _owner_gate.at_send(message, prepared, recipient=phone, channel=channel or "web",
                                        chat_id=chat_id)
    if message is None:
        return None
    if _channels.capability(channel or "", "project_prefix"):   # Projects: no threads → name on top
        from initiatives import threads as _pthreads
        message = await _pthreads.name_prefix(message, prepared.session)

    # Split at paragraph/line/sentence boundaries — never mid-word or inside
    # a code fence — into continuation messages under the same anchor. The
    # FIRST chunk's handle is returned (top of the block, for reactions).
    from v2.message_split import split_for_channel
    first_handle = None
    for _i, _chunk in enumerate(split_for_channel(message, channel) or [message]):
        if _i:
            await asyncio.sleep(0.3)
        _h = await _wa_send_raw(phone, _chunk, channel, chat_id,
                                reply_to=prepared.reply_to, session=prepared.session)
        if first_handle is None:
            first_handle = _h
    # one line per command reply — where it was posted (no-op outside
    # a command's background task).
    from v2 import command_reply as _cr
    _cr.log_posted(channel=channel or "web", chat_id=chat_id or phone,
                   thread=prepared.reply_to, session_id=prepared.session_id,
                   lang=prepared.lang, handle=first_handle)
    return first_handle




# Reusable HTTP client for WhatsApp service (avoids creating new TCP connections per message)
_wa_client: httpx.AsyncClient | None = None


# Per-event-loop clients. An
# httpx.AsyncClient's pooled connections are bound to the loop that opened
# them; a send from a short-lived loop (asyncio.run in a sweep thread) left
# dead transports in the shared pool and the NEXT send on the main loop died
# with "unable to perform operation on <TCPTransport closed=True>; the
# handler is closed" — 2026-10-20 17:06 the user's status reply was lost
# that way. One client per running loop removes the cross-loop sharing.
_wa_clients_by_loop = None  # lazily a weakref.WeakKeyDictionary[loop -> AsyncClient]


def _get_wa_client() -> httpx.AsyncClient:
    global _wa_client, _wa_clients_by_loop
    # _get_running_loop(): the running loop or None (no exception off-loop).
    _loop = asyncio._get_running_loop()
    if _loop is not None:
        import weakref
        if _wa_clients_by_loop is None:
            _wa_clients_by_loop = weakref.WeakKeyDictionary()
        _c = _wa_clients_by_loop.get(_loop)
        if _c is None or _c.is_closed:
            _c = httpx.AsyncClient(timeout=10)
            _wa_clients_by_loop[_loop] = _c
        from observability.loop_lag import start_loop_lag_probe
        start_loop_lag_probe()
        return _c
    if _wa_client is None or _wa_client.is_closed:
        _wa_client = httpx.AsyncClient(timeout=10)
    # P0.5: every send path funnels through here, so it's the one spot
    # that reliably runs on the hot loop — start the lag probe (idempotent).
    from observability.loop_lag import start_loop_lag_probe
    start_loop_lag_probe()
    return _wa_client



async def _wa_send_raw(phone: str, message: str, channel: str = "web", chat_id: str = None,
                       *, reply_to: str | None = None, session: dict | None = None):
    """Send a single message (no chunking). Routes to correct channel service.

    reply_to: channel-native id of the customer message to reply under
    (Slack thread ts / WhatsApp quoted wamid / Telegram reply_to_message_id).
    Returns the channel-native message id when available (so the caller
    can attach reactions to it later), or None on failure.
    """
    # S4 — global outbound secret masking: scrub anything that looks like a
    # secret from EVERY outbound message (errors, status, raw prose), not
    # just the deep-analysis renderer. mask_secrets only (no id-stripping)
    # to avoid mangling legitimate ids in ordinary messages.
    try:
        from v2.agents.deep_analysis.safety import mask_secrets as _mask_secrets
        message = _mask_secrets(message)
    except Exception:
        pass
    # owner-no-internals (owner 2026-11-23): no [evidence …] tag, file path, line number or code
    # identifier in any chat text — also for the senders that bypass wa_send (todo_messages, merged_final_state).
    from v2 import owner_internals as _owner_internals
    message = await _owner_internals.sanitize_for(message, session, recipient=phone, channel=channel,
                                                  chat_id=chat_id)
    # Same for code-host links to a request-only reader (security/code_visibility.py): also for the
    # senders that bypass wa_send.
    from security import code_visibility as _code_vis
    message = _code_vis.redact_for_recipient(phone, message)
    # owner-no-chores + owner-dialect-guard (owner 2026-11-24): no build / test chore for the owner, no
    # English word left in Arabic prose, no broken italics — for every sender, also those that bypass wa_send.
    from v2 import owner_dialect_guard as _owner_dialect
    message = await _owner_dialect.last_mile(message, session)

    # Channel markup: generic Markdown from templates /
    # LLM text (**bold**, [t](u), # headings) → the channel's own syntax, so the
    # customer never sees literal ** in Slack/WhatsApp/Telegram. Never raises.
    from v2.channel_markup import to_channel as _to_channel_markup
    message = _to_channel_markup(message, channel or "web")
    from chat.links import guard as _links_guard  # no mark in / glued to a URL
    message = _links_guard(message)

    # Transport: core never talks to a chat platform directly. Every enabled
    # ChannelAdapter (channels/: web outbox + log by default, plugins for
    # Slack / WhatsApp / Telegram / ...) decides whether it owns the message.
    import channels as _channels
    return await _channels.send_text(phone, message, channel=channel or "web", chat_id=chat_id,
                                     reply_to=reply_to,
                                     session_id=str((session or {}).get("id") or "") if isinstance(session, dict) else "")




async def send_in_thread(user_id: str, message: str, channel: str, chat_id: str | None = None,
                         thread_ts: str | None = None, **_kw):
    """Post `message` inside a thread (thread_ts = its root) on a threaded channel —
    through channels like every other send (the adapter owns the transport)."""
    import channels as _channels
    return await _channels.send_text(user_id, message, channel=channel or _channels.DEFAULT_CHANNEL,
                                     chat_id=chat_id, reply_to=thread_ts)


# ── Emoji reactions on previously-sent messages ──────────────────────
# Per-todo stage indicator: the same announcement message accumulates
# reactions as the pipeline advances (🔍 → 🗺️ → 🔧 → ✅), so the customer
# can scan the channel and see where every todo is without scrolling
# through stage chatter. A chat add-on may declare its own table
# (ChannelAdapter.stage_reactions, e.g. when the platform only allows a
# fixed set of reaction emojis); otherwise the core table below is used.
# Best-effort: a failed reaction never raises — the spec still runs.
STAGE_EMOJI: dict[str, tuple[str, str]] = {
    "analyzing":  ("🔍",   "mag"),
    "planning":   ("🗺️",  "world_map"),
    "running":    ("🔧",   "wrench"),
    "done":       ("✅",   "white_check_mark"),
    "failed":     ("❌",   "x"),
}


def _stage_emoji_for_channel(channel: str, stage: str) -> tuple[str, str] | None:
    """(unicode_emoji, name) for `stage` on `channel`, or None if the stage
    is unknown. The channel adapter's table wins; else the core table."""
    import channels as _channels
    table = _channels.attr((channel or "").strip().lower(), "stage_reactions", {}) or STAGE_EMOJI
    return table.get(stage)


async def wa_react(
    phone: str,
    message_handle: str,
    stage: str,
    channel: str = "web",
    chat_id: str = None,
) -> bool:
    """Add an emoji reaction to a previously-sent message.

    `message_handle` is the value returned by `wa_send` for the message
    you want to react to. `stage` is one of STAGE_EMOJI's keys.

    Best-effort: returns True/False, never raises. A failed reaction is
    logged but does NOT fail the spec — emoji ticks are a UX nicety, not
    a correctness signal.
    """
    if not message_handle or not stage:
        return False
    pair = _stage_emoji_for_channel(channel, stage)
    if not pair:
        print(f"[wa_react] unknown stage {stage!r} for channel {channel!r}", flush=True)
        return False
    unicode_emoji, _name = pair

    # Shadow mode: log instead of acting (mirrors wa_send).
    import os as _shadow_os
    if (_shadow_os.getenv("LOCAL_SHADOW_MODE", "") or "").strip().lower() == "true":
        print(
            f"[shadow] WOULD REACT {unicode_emoji} on {channel}:{phone or chat_id} "
            f"msg={message_handle[:20]}",
            flush=True,
        )
        return False

    import channels as _channels
    return await _channels.react(phone, message_handle, unicode_emoji, channel=channel or "web", chat_id=chat_id)


async def store_lid_mapping(phone: str, tenant_id: str = "") -> bool:
    """WhatsApp LID discovery lives in the WhatsApp channel plugin; no-op in core."""
    return False


async def discover_all_lid_mappings():
    """WhatsApp LID discovery lives in the WhatsApp channel plugin; no-op in core."""
    return 0

async def wa_typing(phone: str, typing: bool = True, channel: str = "web", chat_id: str = ""):
    """Typing indicator through the channel adapter that owns ``channel`` (if any)."""
    try:
        import channels as _channels
        await _channels.typing(phone, typing, channel=channel or "web", chat_id=chat_id or None)
    except Exception:  # noqa: BLE001
        pass

# ── Mission Control WebSocket Manager ────────────────────────────────
from fastapi import WebSocket


class _MissionManager:
    """Broadcasts live agent events to connected Mission Control clients."""
    def __init__(self):
        self._clients: list[WebSocket] = []
        self._lock = asyncio.Lock()

    async def connect(self, ws: WebSocket):
        await ws.accept()
        async with self._lock:
            self._clients.append(ws)

    async def disconnect(self, ws: WebSocket):
        async with self._lock:
            self._clients = [c for c in self._clients if c is not ws]

    async def broadcast(self, event: dict):
        msg = json.dumps(event, ensure_ascii=False)
        dead = []
        for ws in list(self._clients):
            try:
                await ws.send_text(msg)
            except Exception:
                dead.append(ws)
        for ws in dead:
            await self.disconnect(ws)

missions_mgr = _MissionManager()

# ── Indexing helpers ──────────────────────────────────────────────────
_INDEX_LOCK: asyncio.Lock | None = None

def _get_index_lock() -> asyncio.Lock:
    global _INDEX_LOCK
    if _INDEX_LOCK is None:
        _INDEX_LOCK = asyncio.Lock()
    return _INDEX_LOCK

async def _run_index(phone: str, pid: str, project: dict):
    """Runs indexing without lock — called from within a prior lock."""
    from indexer.scanner import index_project
    try:
        loop = asyncio.get_event_loop()
        results = await loop.run_in_executor(None, index_project, pid, project)
        lines = [f"✅ *{project['name']} indexing complete!*\n"]
        for res in results:
            repo_name = res.get("repo", "repo")
            if res.get("ok"):
                lines.append(f"• {repo_name}: {res.get('files_indexed', 0)} files 📂")
            else:
                lines.append(f"• {repo_name}: ❌ {res.get('message', 'Unknown error')}")
        await wa_send(phone, "\n".join(lines))
    except Exception as e:
        print(f"[index_notify error] {e}")
        await wa_send(phone, f"❌ Indexing failed: {str(e)}")

async def _index_and_notify(phone: str, pid: str, project: dict):
    """Indexes a single project — holds the lock for the entire duration."""
    async with _get_index_lock():
        await _run_index(phone, pid, project)

# ── Diff / approval utilities ─────────────────────────────────────────
def _build_diff_block(files_changed: list, pr_url: str = "") -> str:
    """Builds a summary of changes for notification"""
    if not files_changed:
        return ""
    lines = [f"📝 *Modified files ({len(files_changed)}):*"]
    for f in files_changed[:6]:
        ext = f.split(".")[-1] if "." in f else ""
        icon = {"py": "🐍", "js": "🟨", "ts": "🔷", "cs": "🔵",
                "java": "☕", "go": "🐹", "rb": "💎", "html": "🌐",
                "css": "🎨", "json": "📦", "md": "📄"}.get(ext, "📄")
        short = "/".join(f.split("/")[-2:]) if "/" in f else f
        lines.append(f"  {icon} {short}")
    if len(files_changed) > 6:
        lines.append(f"  ... and {len(files_changed) - 6} more files")
    lines.append("")
    return "\n".join(lines) + "\n"


def _extract_approval(response: str) -> dict | None:
    """
    The agent returns a line in the format:
    APPROVAL_REQUESTED::<action>::<description>::<changes_json>
    """
    if "APPROVAL_REQUESTED::" in response:
        parts = response.split("APPROVAL_REQUESTED::", 1)[1].split("::", 2)
        if len(parts) >= 3:
            return {"action": parts[0].strip(), "description": parts[1].strip(), "changes_json": parts[2].strip()}
        elif len(parts) == 2:
            return {"action": parts[0].strip(), "description": parts[1].strip(), "changes_json": "{}"}

    keywords = ["need approval", "request_approval"]
    if any(kw in response for kw in keywords):
        desc = response.split("\n")[0][:200]
        return {"action": "code_change", "description": desc, "changes_json": "{}"}

    return None
