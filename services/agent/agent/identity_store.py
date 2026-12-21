"""
identity_store.py — PostgreSQL-backed JID→canonical_phone identity mapping.

Replaces the ad-hoc JSON phone field approach for LID (linked device) resolution.
"""
import db


def store_identity(jid: str, canonical_phone: str):
    """Store or update a JID→canonical_phone mapping."""
    db.store_identity(jid, canonical_phone)


def lookup_canonical(jid: str) -> str | None:
    """
    Look up the canonical phone for a JID.
    Returns the canonical phone string, or None if not found.
    """
    try:
        return db.lookup_identity(jid)
    except Exception as e:
        print(f"[identity_store] lookup error: {e}")
        return None


def migrate_from_users_json(users: dict):
    """
    One-time migration: scan users.json for entries that have a 'phone' field
    (LID entries) and insert them into the identities table.
    """
    migrated = 0
    for jid, entry in users.items():
        base_phone = entry.get("phone")
        if base_phone and base_phone != jid:
            store_identity(jid, base_phone)
            migrated += 1
    if migrated:
        print(f"[identity_store] migrated {migrated} JID→phone mappings from users.json")
    return migrated
