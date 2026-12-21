"""addons/slack/identity.py — Slack user -> Squad user (slack_user_map, then channel_identities)."""
from __future__ import annotations

from chat.repo import _exec
from observability.logging import get_logger

log = get_logger("addons.slack.identity")


def slack_user(team_id: str, slack_user_id: str, tenant_id: str) -> str:
    """Clicker -> Squad user id: slack_user_map (tenant-scoped), then an
    active channel_identities row. '' = unknown (never auto-created on a card)."""
    r = _exec("SELECT squadcode_user_id FROM slack_user_map WHERE slack_user_id = %s "
              "AND slack_team_id = %s AND tenant_id = %s LIMIT 1",
              (slack_user_id, team_id, tenant_id), fetch="one")
    if r and r.get("squadcode_user_id"):
        return r["squadcode_user_id"]
    try:
        r = _exec("SELECT user_id FROM channel_identities WHERE channel = 'slack' AND "
                  "scope = %s AND external_id = %s AND tenant_id = %s AND status = 'active' "
                  "LIMIT 1", (team_id, slack_user_id, tenant_id), fetch="one")
    except Exception as e:  # table missing in an old env -> mapping only
        log.debug("chat_identity_lookup_failed", error=str(e)[:120])
        r = None
    return (r or {}).get("user_id") or ""
