"""addons/identity_backfill.py — idempotent backfill of channel_identities (CHAT-UX §2.8).

Sources (read-only on the hot tables; writes only channel_identities):
  * Slack    ← slack_user_map (slack_user_id @ slack_team_id → user, tenant).
               slack_user_map stays the Slack write path in v1.
  * WhatsApp ← users.phone (scope ''), one row per (tenant, phone). A phone
               that exists in several tenants gets one row per tenant — the
               unique key includes tenant_id, so nothing is ever merged
               across tenants (2026-05-11 lesson).
  * Telegram ← channels.json is imported in P4 (node store), not here.

Idempotent: INSERT … SELECT … ON CONFLICT DO NOTHING on the table's unique
key (channel, scope, external_id, tenant_id); re-running inserts nothing new.
Runs under a short statement/lock timeout. Default is a DRY RUN (counts
only); pass --apply to write.

    cd services/agent && python -m addons.identity_backfill            # dry run
    cd services/agent && python -m addons.identity_backfill --apply
"""
from __future__ import annotations

import argparse
import sys

TIMEOUTS = ("SET LOCAL statement_timeout = '30s'", "SET LOCAL lock_timeout = '3s'")

SLACK_SELECT = (
    "SELECT m.tenant_id, m.squadcode_user_id, 'slack', m.slack_team_id, m.slack_user_id, "
    "'backfill', now() "
    "FROM slack_user_map m "
    "WHERE COALESCE(m.tenant_id, '') <> '' AND COALESCE(m.squadcode_user_id, '') <> '' "
    "AND COALESCE(m.slack_user_id, '') <> ''"
)
WHATSAPP_SELECT = (
    "SELECT u.tenant_id, u.id, 'whatsapp', '', u.phone, 'backfill', now() "
    "FROM users u "
    "WHERE COALESCE(u.tenant_id, '') <> '' AND COALESCE(u.phone, '') <> ''"
)
_INSERT = ("INSERT INTO channel_identities "
           "(tenant_id, user_id, channel, scope, external_id, verified_via, verified_at) ")
_CONFLICT = " ON CONFLICT ON CONSTRAINT uq_channel_identities DO NOTHING"

STATEMENTS = (
    ("slack", _INSERT + SLACK_SELECT + _CONFLICT),
    ("whatsapp", _INSERT + WHATSAPP_SELECT + _CONFLICT),
)


def run(cur, *, apply: bool = False) -> dict:
    """Backfill on an open cursor (caller owns the transaction). Returns
    {source: rows} — candidate rows on a dry run, inserted rows on apply."""
    for s in TIMEOUTS:
        cur.execute(s)
    out = {}
    for source, sql in STATEMENTS:
        if apply:
            cur.execute(sql)
            out[source] = int(getattr(cur, "rowcount", 0) or 0)
        else:
            select = sql[len(_INSERT):-len(_CONFLICT)]
            cur.execute(f"SELECT count(*) AS n FROM ({select}) s")
            row = cur.fetchone()
            out[source] = int((row or {}).get("n", 0) if isinstance(row, dict)
                              else (row or (0,))[0])
    return out


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--apply", action="store_true", help="write (default: dry run)")
    a = p.parse_args(argv)
    import db  # noqa: PLC0415
    with db.get_cursor() as cur:
        res = run(cur, apply=a.apply)
    sys.stdout.write(("applied " if a.apply else "dry-run ") + str(res) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
