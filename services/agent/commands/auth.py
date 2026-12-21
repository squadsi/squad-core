"""commands/auth.py — default AuthService implementation.

Reads identity off the existing user table (core channels) or the chat
add-on's resolve_actor (channels.ChannelAdapter); every authenticated user
in the user's tenant has the `tenant_member` scope. Owner / admin
scopes are reserved for future commands and resolve via the existing
roles store (see project_roles_v2 memory).

This implementation is intentionally simple:
  * Resolve(channel, channel_user_id) → Actor or None
  * has_scope(actor, scope) → bool

Anything richer (per-channel SSO, OAuth-bound tokens) is out of scope
for the v1 control plane. Hook points are here when we get there.
"""
from __future__ import annotations

import logging
from typing import Optional

from .services import Actor, AuthService

_log = logging.getLogger("squadcode.commands.auth")


class DefaultAuthService:
    """Resolves callers via identity.resolver + the existing role store.

    Caching: NONE for now. Every dispatch round-trips the user table.
    The scale here is "humans typing /commands", so we're talking
    O(10s/min) lookups. If that ever changes we add a 60s LRU here.
    """

    async def resolve(
        self,
        channel: str,
        channel_user_id: str,
        meta: Optional[dict] = None,
    ) -> Optional[Actor]:
        """Core channels (web, cli, test): the sender handle is a Squad user's
        conversation key (users.phone — "web:<user id>" for the operator) or
        the user id itself, scoped to the tenant the pipeline verified.
        Chat add-ons: ChannelAdapter.resolve_actor maps their own ids; an
        add-on that does not know the sender (or no add-on) = refused."""
        meta = meta or {}
        verified = (meta.get("verified_tenant_id") or "").strip()
        try:
            import channels as _channels
            adapter = _channels.adapter_for(channel)
        except Exception as e:  # noqa: BLE001
            _log.warning("auth.resolve.channels_failed: %s", str(e)[:200])
            adapter = None
        if adapter is not None:
            try:
                got = await adapter.resolve_actor(channel_user_id, meta)
            except Exception as e:  # noqa: BLE001
                _log.warning("auth.resolve.adapter_failed: %s %s", channel, str(e)[:200])
                got = None
            if not got or not got.get("tenant_id"):
                return None
            if verified and got["tenant_id"] != verified:
                return None   # never cross into another tenant
            return Actor(tenant_id=got["tenant_id"], user_id=got.get("user_id") or "",
                         channel=channel, label=f"{channel}:{(channel_user_id or '')[:24]}")
        if not channel_user_id:
            return None
        try:
            from identity import resolver
            user = resolver.get_user(channel_user_id) or resolver.get_user_by_id(channel_user_id)
        except Exception as e:  # noqa: BLE001
            _log.warning("auth.resolve.user_lookup_failed: %s", str(e)[:200])
            return None
        tenant_id = (user or {}).get("tenant_id") or ""
        if not user or not tenant_id or (verified and tenant_id != verified):
            # Unknown sender, or a known one from another tenant: refuse. (Plain %s
            # logging: the stdlib logger raises on structlog-style kwargs.)
            _log.warning("auth.resolve.unknown_sender: %s", channel)
            return None
        return Actor(
            tenant_id=tenant_id,
            user_id=user.get("id") or "",
            channel=channel,
            label=f"{channel}:{(channel_user_id or '')[:24]}",
        )

    async def has_scope(self, actor: Actor, scope: str) -> bool:
        """v1: every resolved actor has `tenant_member`. `admin`/`owner`
        wire into the role store later. Unknown scopes default DENY."""
        if scope == "tenant_member":
            return bool(actor.tenant_id)
        if scope in ("admin", "owner"):
            # Hook here when role-checks land. Conservative deny for now
            # so we never accidentally surface admin commands.
            return False
        return False






# Type-check at import time.
assert isinstance(DefaultAuthService(), AuthService)
