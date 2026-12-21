"""Built-in adapters: web outbox, log/CLI, generic webhook."""
from __future__ import annotations

import collections
import json
import os
import threading

from channels.base import ChannelAdapter, OutboundMessage, Reaction
from observability.logging import get_logger

_log = get_logger("channels.builtin")


class WebAdapter(ChannelAdapter):
    """Keeps the last N messages for the admin UI, the API and the squad CLI.

    Shared across processes (API workers + the job worker) through Redis when
    REDIS_URL is set (list sq:web_outbox, capped at SQ_WEB_OUTBOX_SIZE,
    default 2000); otherwise an in-process ring buffer. Persisted history
    lives in the engine's own tables (sessions, initiatives) - this is the
    live feed. web-outbox-redis off forces the in-process buffer.
    """

    name = "web"
    mirror = True
    _KEY = "sq:web_outbox"

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._size = int(os.getenv("SQ_WEB_OUTBOX_SIZE", "2000"))
        self._buf: collections.deque[dict] = collections.deque(maxlen=self._size)
        self._redis = None
        if os.getenv("REDIS_URL"):
            try:
                import redis  # noqa: PLC0415

                self._redis = redis.from_url(os.environ["REDIS_URL"], socket_timeout=2, socket_connect_timeout=2,
                                             decode_responses=True)
            except Exception as e:  # noqa: BLE001 - fall back to the in-process buffer
                _log.warning("channels.web_outbox_redis_unavailable", error=type(e).__name__)
                self._redis = None

    def _push(self, item: dict) -> None:
        if self._redis is not None:
            try:
                pipe = self._redis.pipeline()
                pipe.rpush(self._KEY, json.dumps(item, ensure_ascii=False, default=str))
                pipe.ltrim(self._KEY, -self._size, -1)
                pipe.execute()
                return
            except Exception as e:  # noqa: BLE001
                _log.warning("channels.web_outbox_redis_write_failed", error=type(e).__name__)
        with self._lock:
            self._buf.append(item)

    def _all(self) -> list[dict]:
        if self._redis is not None:
            try:
                return [json.loads(x) for x in self._redis.lrange(self._KEY, 0, -1)]
            except Exception as e:  # noqa: BLE001
                _log.warning("channels.web_outbox_redis_read_failed", error=type(e).__name__)
        with self._lock:
            return list(self._buf)

    async def send(self, msg: OutboundMessage) -> str | None:
        self._push(msg.to_dict())
        return msg.id

    async def react(self, reaction: Reaction) -> bool:
        if self._redis is not None:
            self._push({"id": "react_" + reaction.message_id, "to": reaction.to, "reaction_to": reaction.message_id,
                        "emoji": reaction.emoji, "channel": reaction.channel, "text": "",
                        "created_at": __import__("time").time()})
            return True
        with self._lock:
            for m in reversed(self._buf):
                if m["id"] == reaction.message_id:
                    m.setdefault("reactions", []).append(reaction.emoji)
                    return True
        return False

    def list(self, to: str | None = None, since: float = 0.0, limit: int = 100) -> list[dict]:
        items = [m for m in self._all() if (to is None or m.get("to") == to) and float(m.get("created_at") or 0) > since]
        return items[-limit:]


class LogAdapter(ChannelAdapter):
    """Logs every message as metadata only (recipient, channel, id, size) —
    message text never goes to logs (observability/log_privacy). Read the
    text from the web outbox (GET /api/channels/outbox)."""

    name = "log"
    mirror = True

    async def send(self, msg: OutboundMessage) -> str | None:
        _log.info("channels.message", to=msg.to, channel=msg.channel, msg_id=msg.id,
                  chars=len(msg.text or ""), card=bool(msg.card))
        return None


class WebhookAdapter(ChannelAdapter):
    """POSTs every message as JSON to SQ_CHANNEL_WEBHOOK_URL (bring your own bridge).

    Optional HMAC: SQ_CHANNEL_WEBHOOK_SECRET signs the body (X-Squad-Signature: sha256=...).
    """

    name = "webhook"
    mirror = True

    async def send(self, msg: OutboundMessage) -> str | None:
        url = os.getenv("SQ_CHANNEL_WEBHOOK_URL", "").strip()
        if not url:
            return None
        import hashlib
        import hmac

        import httpx

        body = json.dumps(msg.to_dict(), ensure_ascii=False).encode()
        headers = {"Content-Type": "application/json"}
        secret = os.getenv("SQ_CHANNEL_WEBHOOK_SECRET", "")
        if secret:
            headers["X-Squad-Signature"] = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        try:
            async with httpx.AsyncClient(timeout=10) as c:
                r = await c.post(url, content=body, headers=headers)
            if r.status_code >= 400:
                _log.error("channels.webhook_status", status=r.status_code)
                return None
            try:
                return (r.json() or {}).get("id") or msg.id
            except Exception as e:  # noqa: BLE001 - non-JSON 2xx is fine
                _log.debug("channels.webhook_non_json", error=type(e).__name__)
                return msg.id
        except Exception as e:  # noqa: BLE001
            _log.error("channels.webhook_failed", error=type(e).__name__)
            return None
