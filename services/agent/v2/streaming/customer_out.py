"""The SINGLE customer-facing send door.

Every byte that reaches a customer goes through `send(kind, …)`:
  * `kind="progress"` REQUIRES a curated `CustomerEvent` → persisted (durable
    log + atomic seq) → rendered → sent. This is the redaction-by-
    construction door: a progress send can ONLY carry a scrubbed event.
  * `kind ∈ {prompt, error, result}` is the explicit allow-list for the
    already-customer-safe paths (clarifying questions, scrubbed errors, the
    final PR result). They send `text` as-is.

The underlying transport (`send_fn`, today `wa_send`) is injected, so this
module is the one place to audit. The FINAL migration step — renaming
`wa_send → _raw_send` module-private + routing the ~63 legacy
`_safe_wa_send` progress sites + the spec-gen heartbeat through THIS door,
plus a CI guard that greps for `_raw_send` outside this module — is what
makes the guarantee total. Until then this door is the NEW path that newly-
routed feeders use; nothing here can leak (progress requires a scrubbed
event), but the OLD direct sends still bypass it (tracked in the plan).

Never raises into the caller — a streaming/send failure must not break a
spec.
"""
from __future__ import annotations

from typing import Awaitable, Callable, Optional

from v2.streaming import render, store
from v2.streaming.curate import CustomerEvent

_KINDS = frozenset({"progress", "prompt", "error", "result"})

# Transport: async fn(phone, message, channel, chat_id) -> None
SendFn = Callable[[str, str, str, Optional[str]], Awaitable[None]]


async def send(
    kind: str,
    *,
    tenant_id: str,
    spec_ref: str,
    phone: str,
    channel: str,
    chat_id: Optional[str],
    send_fn: SendFn,
    event: Optional[CustomerEvent] = None,
    text: Optional[str] = None,
) -> None:
    """The only door. Progress requires a curated CustomerEvent (persisted +
    rendered); prompt/error/result send `text` as-is (allow-list)."""
    try:
        if kind not in _KINDS:
            return
        if kind == "progress":
            # A progress send can ONLY carry a curated, scrubbed event.
            if not isinstance(event, CustomerEvent):
                return
            persisted = store.persist_event(tenant_id, spec_ref, event) or event
            msg = render.render_chat(persisted)
            if msg:
                await send_fn(phone, msg, channel, chat_id)
        else:
            # prompt / error / result — already customer-safe upstream.
            if text:
                await send_fn(phone, text, channel, chat_id)
    except Exception:
        return


__all__ = ["send", "SendFn"]
