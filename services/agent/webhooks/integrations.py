"""
webhooks/integrations.py — Manages integration settings: Sentry / Linear / Jira.
Backed by PostgreSQL (integrations table).
"""
from datetime import datetime, timezone

from psycopg2.extras import Json

import db
from observability.logging import get_logger

_log = get_logger("webhooks.integrations")

# Platforms whose stored credentials are encrypted at rest (security/
# secret_box.py). Sentry: integrations.secret = the Sentry auth token
# (api/live_logs_connect) or the webhook client secret (webhooks/connector),
# plus extra.auth_token on the connector path.
ENCRYPTED_PLATFORMS = frozenset({"sentry"})
_SECRET_EXTRA_KEYS = ("auth_token",)


def _seal(platform: str, secret: str, extra: dict) -> tuple[str, dict]:
    if platform not in ENCRYPTED_PLATFORMS:
        return secret, extra
    from security.secret_box import encrypt
    extra = dict(extra)
    for k in _SECRET_EXTRA_KEYS:
        if extra.get(k):
            extra[k] = encrypt(extra[k])
    return encrypt(secret), extra


def _open(platform: str, secret: str | None, extra: dict | None) -> tuple[str, dict]:
    extra = dict(extra or {})
    if platform not in ENCRYPTED_PLATFORMS:
        return secret or "", extra
    from security.secret_box import decrypt
    for k in _SECRET_EXTRA_KEYS:
        if extra.get(k):
            extra[k] = decrypt(extra[k])
    return decrypt(secret), extra


def migrate_plaintext_secrets() -> dict:
    """Idempotently encrypt legacy plaintext rows of ENCRYPTED_PLATFORMS.
    Only rows with a plaintext value are rewritten (compare-and-set on the
    old value). Returns counts; never logs or returns secret values."""
    from security.secret_box import available, encrypt, is_encrypted
    out = {"scanned": 0, "encrypted": 0, "skipped_no_key": 0}
    with db.get_cursor() as cur:
        cur.execute("SELECT platform, external_key, secret, extra FROM integrations WHERE platform = ANY(%s)",
                    (list(ENCRYPTED_PLATFORMS),))
        rows = [dict(r) for r in cur.fetchall()]
        for r in rows:
            out["scanned"] += 1
            extra = r.get("extra") or {}
            plain = (r.get("secret") and not is_encrypted(r["secret"])) or any(
                extra.get(k) and not is_encrypted(extra[k]) for k in _SECRET_EXTRA_KEYS)
            if not plain:
                continue
            if not available():
                out["skipped_no_key"] += 1
                continue
            new_secret, new_extra = _seal(r["platform"], r.get("secret") or "", extra)
            cur.execute("UPDATE integrations SET secret=%s, extra=%s "
                        "WHERE platform=%s AND external_key=%s AND secret IS NOT DISTINCT FROM %s",
                        (new_secret, Json(new_extra), r["platform"], r["external_key"], r.get("secret")))
            out["encrypted"] += cur.rowcount
    _log.info("integrations.secret_migration", **out)
    return out


def get_all() -> dict:
    """Return all integrations as {platform: {external_key: {...}}}."""
    with db.get_cursor() as cur:
        cur.execute("SELECT * FROM integrations")
        result: dict = {}
        for row in cur.fetchall():
            r = dict(row)
            platform = r["platform"]
            ext_key  = r["external_key"]
            secret, extra = _open(platform, r["secret"], r.get("extra"))
            result.setdefault(platform, {})[ext_key] = {
                "project_id":   r["project_id"],
                "secret":       secret,
                "connected_at": str(r.get("connected_at", "")),
                **extra,
            }
        return result


def set_integration(platform: str, external_key: str, project_id: str,
                    secret: str = "", extra: dict = None):
    secret, extra = _seal(platform, secret or "", extra or {})
    with db.get_cursor() as cur:
        cur.execute("""
            INSERT INTO integrations (platform, external_key, project_id, secret, extra, connected_at)
            VALUES (%s,%s,%s,%s,%s,%s)
            ON CONFLICT (platform, external_key) DO UPDATE SET
                project_id=EXCLUDED.project_id,
                secret=EXCLUDED.secret,
                extra=EXCLUDED.extra,
                connected_at=EXCLUDED.connected_at
        """, (platform, external_key, project_id, secret,
              Json(extra or {}), datetime.now(timezone.utc)))


def remove_integration(platform: str, external_key: str) -> bool:
    with db.get_cursor() as cur:
        cur.execute("DELETE FROM integrations WHERE platform=%s AND external_key=%s",
                    (platform, external_key))
        return cur.rowcount > 0


def resolve_project(platform: str, external_key: str) -> tuple[str | None, str | None]:
    with db.get_cursor() as cur:
        cur.execute("SELECT project_id, secret FROM integrations WHERE platform=%s AND external_key=%s",
                    (platform, external_key))
        row = cur.fetchone()
        if row:
            return row["project_id"], _open(platform, row["secret"], None)[0]

        # Partial match
        cur.execute("SELECT external_key, project_id, secret FROM integrations WHERE platform=%s",
                    (platform,))
        for row in cur.fetchall():
            key = row["external_key"]
            if external_key.lower().startswith(key.lower()) or key.lower() in external_key.lower():
                return row["project_id"], _open(platform, row["secret"], None)[0]

    return None, None


def list_integrations() -> str:
    cfg = get_all()
    if not cfg:
        return "No integrations configured."

    lines = ["🔌 *Configured Integrations:*\n"]
    icons = {"sentry": "🐛", "linear": "📐", "jira": "🎫"}

    for platform, entries in cfg.items():
        icon = icons.get(platform, "🔗")
        lines.append(f"{icon} *{platform.capitalize()}*")
        for ext_key, info in entries.items():
            pid = info.get("project_id", "?")
            lines.append(f"  • `{ext_key}` → {pid}")
        lines.append("")

    lines.append("To add an integration:\n/integrate sentry <ext-key> <project_id> [secret]")
    return "\n".join(lines)
